"""Refusals a model can act on: why (kind), the numbers behind it, and what to do next."""

from dataclasses import dataclass
from enum import StrEnum

from tollbooth.clock import Seconds
from tollbooth.ledger import TaskSnapshot


class Kind(StrEnum):
    """Why the call was refused."""

    RATE_LIMITED = "rate_limited"
    TOO_EARLY = "too_early"
    CAPACITY_REDUCED = "capacity_reduced"
    OVERLOADED = "overloaded"
    BUDGET_EXHAUSTED = "budget_exhausted"
    COST_TOO_LARGE = "cost_too_large"
    BACKEND_FAILED = "backend_failed"
    BACKEND_UNAVAILABLE = "backend_unavailable"
    ESTIMATE_EXCEEDED = "estimate_exceeded"
    TOO_MANY_AGENTS = "too_many_agents"
    TOO_MANY_IN_FLIGHT = "too_many_in_flight"


class RetryKind(StrEnum):
    """What the `retry_after_s` next to it is worth."""

    PROMISE = "promise"  # a slot and the budget are reserved
    HINT = "hint"  # a best estimate, not guaranteed
    NONE = "none"  # waiting will not help


class LostPromise(StrEnum):
    """Why a promise this caller held no longer stands."""

    EXPIRED = "expired"  # came back after the window closed
    FORFEITED = "forfeited"  # asked for more than was promised
    REVOKED = "revoked"  # withdrawn by the server; `kind` says why


@dataclass(slots=True, frozen=True)
class Lost:
    """A lost promise, reported once on its owner's next contact."""

    why: LostPromise
    late_by_s: Seconds | None = None


@dataclass(slots=True, frozen=True)
class NextStep:
    action: str
    detail: str


@dataclass(slots=True, frozen=True)
class Refusal:
    kind: Kind
    message: str
    numbers: dict[str, int | float]
    retry_after_s: Seconds | None
    retry_after_kind: RetryKind
    next_steps: tuple[NextStep, ...]
    retry_before_s: Seconds | None = None  # the promise's deadline
    lost_promise: LostPromise | None = None

    def __post_init__(self) -> None:
        if not self.numbers:
            raise ValueError("a refusal must carry numbers")
        if not self.next_steps:
            raise ValueError("a refusal must carry next_steps")
        if (self.retry_after_s is None) != (self.retry_after_kind is RetryKind.NONE):
            raise ValueError("retry_after_s is null exactly when retry_after_kind is none")
        if (self.retry_before_s is None) != (self.retry_after_kind is not RetryKind.PROMISE):
            raise ValueError("retry_before_s is set exactly when retry_after_kind is promise")


_BACKEND_RETRY_HINT: Seconds = 1.0
_RESERVED = "A slot and the budget for this call are reserved for you."
_WAIT_AND_RESEND = NextStep(
    "wait_then_retry", "Wait retry_after_s, then resend the same request; it will be admitted."
)


def _refusal(
    kind: Kind,
    message: str,
    numbers: dict[str, int | float],
    retry_after_s: Seconds | None,
    retry_after_kind: RetryKind,
    next_steps: tuple[NextStep, ...],
    *,
    retry_before_s: Seconds | None = None,
    lost: Lost | None = None,
) -> Refusal:
    """Build a refusal, telling the caller first about a promise it held and lost."""
    if lost is None:
        return Refusal(
            kind, message, numbers, retry_after_s, retry_after_kind, next_steps, retry_before_s
        )
    if lost.why is LostPromise.EXPIRED and lost.late_by_s is not None:
        numbers = {**numbers, "late_by_s": lost.late_by_s}
        preface = f"Your earlier reservation expired {lost.late_by_s:.1f} s before you returned. "
    elif lost.why is LostPromise.FORFEITED:
        preface = "You asked for more than your reservation covered, so it was released. "
    else:
        preface = (
            "Your earlier reservation was withdrawn: the limit was cut, or the backend went "
            "down, and your slot could no longer be kept. "
        )
    return Refusal(
        kind,
        preface + message,
        numbers,
        retry_after_s,
        retry_after_kind,
        next_steps,
        retry_before_s,
        lost.why,
    )


def budget_exhausted(task: TaskSnapshot, cost: int, lost: Lost | None = None) -> Refusal:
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
    return _refusal(Kind.BUDGET_EXHAUSTED, message, numbers, None, RetryKind.NONE, steps, lost=lost)


def backend_failed(task: TaskSnapshot, cost: int, failure: str) -> Refusal:
    return _refusal(
        Kind.BACKEND_FAILED,
        f"The call was admitted but the backend failed ({failure}). Nothing was charged; "
        f"the {cost} reserved units are back in the budget. The retry time is an estimate.",
        {"cost": cost, "charged": 0, "remaining": task.remaining},
        _BACKEND_RETRY_HINT,
        RetryKind.HINT,
        (
            NextStep(
                "wait_then_retry",
                "Wait retry_after_s, then resend the same request; admission is not guaranteed.",
            ),
            NextStep("report_upward", "If it keeps failing, tell the parent agent."),
        ),
    )


def estimate_exceeded(task: TaskSnapshot, cost: int) -> Refusal:
    return _refusal(
        Kind.ESTIMATE_EXCEEDED,
        f"The call needed more than the {cost} units you estimated, so it was stopped at the "
        f"estimate. The {cost} units are charged and no result was produced.",
        {"cost": cost, "consumed": cost, "remaining": task.remaining},
        0.0,
        RetryKind.HINT,
        (
            NextStep(
                "raise_estimate",
                f"Resend with an estimate above {cost} if the budget allows; "
                f"{task.remaining} units remain.",
            ),
            NextStep("narrow_query", "Or narrow the query so it fits the estimate."),
            NextStep("report_upward", "If neither is possible, tell the parent agent."),
        ),
    )


def rate_limited(
    cost: int,
    wait: Seconds,
    window: Seconds,
    limit: float,
    available_now: float,
    queued_units_ahead: int,
    lost: Lost | None,
) -> Refusal:
    if queued_units_ahead:
        why = (
            f"{queued_units_ahead} units are queued ahead of you; your slot opens in {wait:.2f} s."
        )
    else:
        why = (
            f"This call needs {cost} units and {available_now:g} are available right now; "
            f"capacity for it will have built up in {wait:.2f} s."
        )
    return _refusal(
        Kind.RATE_LIMITED,
        f"{why} {_RESERVED}",
        {
            "cost": cost,
            "limit_units_per_s": limit,
            "available_now_units": available_now,
            "queued_units_ahead": queued_units_ahead,
        },
        wait,
        RetryKind.PROMISE,
        (_WAIT_AND_RESEND,),
        retry_before_s=wait + window,
        lost=lost,
    )


def too_early(
    cost: int, promised_cost: int, remaining_wait: Seconds, remaining_window: Seconds
) -> Refusal:
    return _refusal(
        Kind.TOO_EARLY,
        f"You hold a reserved slot that opens in {remaining_wait:.2f} s. "
        "Nothing was lost by asking early.",
        {"cost": cost, "promised_cost": promised_cost},
        remaining_wait,
        RetryKind.PROMISE,
        (_WAIT_AND_RESEND,),
        retry_before_s=remaining_window,
    )


def capacity_reduced(
    cost: int,
    remaining_wait: Seconds,
    remaining_window: Seconds,
    limit: float,
    times_rescheduled: int,
) -> Refusal:
    steps: tuple[NextStep, ...] = (_WAIT_AND_RESEND,)
    if times_rescheduled > 1:  # a backend that keeps shrinking: offer a way out of the loop
        steps = (
            *steps,
            NextStep("narrow_query", "A cheaper query needs a shorter slot and may fit sooner."),
            NextStep("report_upward", "If the work is urgent, tell the parent agent."),
        )
    return _refusal(
        Kind.CAPACITY_REDUCED,
        f"The backend slowed down, so the limit was cut to {limit:g} units/s and your slot "
        f"moved. You kept your place in line; it now opens in {remaining_wait:.2f} s. "
        f"{_RESERVED}",
        {"cost": cost, "limit_units_per_s": limit, "times_rescheduled": times_rescheduled},
        remaining_wait,
        RetryKind.PROMISE,
        steps,
        retry_before_s=remaining_window,
    )


def overloaded(
    cost: int, wait: Seconds, max_wait: Seconds, limit: float, lost: Lost | None
) -> Refusal:
    hint = wait - max_wait
    return _refusal(
        Kind.OVERLOADED,
        f"The queue is too long: this call would wait {wait:.1f} s and the longest wait that "
        f"can be promised is {max_wait:g} s. Nothing was reserved. In about {hint:.1f} s the "
        "queue should be short enough to ask again; that is an estimate.",
        {"cost": cost, "wait_needed_s": wait, "max_wait_s": max_wait, "limit_units_per_s": limit},
        hint,
        RetryKind.HINT,
        (
            NextStep(
                "wait_then_retry", "Wait retry_after_s and ask again; admission is not guaranteed."
            ),
            NextStep("narrow_query", "A cheaper query needs a shorter slot and may fit sooner."),
            NextStep("report_upward", "If the work is urgent, tell the parent agent."),
        ),
        lost=lost,
    )


def cost_too_large(cost: int, max_cost: int, lost: Lost | None) -> Refusal:
    return _refusal(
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
        lost=lost,
    )


def too_many_agents(
    agents: int, max_agents: int, lost: Lost | None, service_wide: bool = False
) -> Refusal:
    if service_wide:
        message = (
            f"The service already remembers {agents} agents across all tasks, the most it "
            "keeps, and this agent_id is new. Agents a task already knows are still served."
        )
        numbers: dict[str, int | float] = {"agents_total": agents, "max_agents_total": max_agents}
    else:
        message = (
            f"This task already has {agents} agents, the most one task may have, and this "
            "agent_id is new to it. Agents the task already knows are still served."
        )
        numbers = {"agents": agents, "max_agents_per_task": max_agents}
    return _refusal(
        Kind.TOO_MANY_AGENTS,
        message,
        numbers,
        None,
        RetryKind.NONE,
        (
            NextStep("reuse_agent_id", "Send the call under an agent_id this task already uses."),
            NextStep("report_upward", "Or tell the parent agent the task has too many agents."),
        ),
        lost=lost,
    )


def too_many_in_flight(in_flight: int, max_in_flight: int) -> Refusal:
    return _refusal(
        Kind.TOO_MANY_IN_FLIGHT,
        f"The service is already running {in_flight} backend calls, the most it runs at once. "
        "Nothing was reserved or charged, and a reservation you hold is unchanged. "
        "The retry time is an estimate.",
        {"in_flight": in_flight, "max_in_flight": max_in_flight},
        1.0,
        RetryKind.HINT,
        (
            NextStep(
                "wait_then_retry",
                "Wait retry_after_s, then resend the same request; admission is not guaranteed.",
            ),
            NextStep("report_upward", "If it keeps happening, tell the parent agent."),
        ),
    )


def backend_unavailable(next_check_in: Seconds, lost: Lost | None) -> Refusal:
    return _refusal(
        Kind.BACKEND_UNAVAILABLE,
        "The backend is failing, so no calls are being sent to it. Nothing was reserved or "
        f"charged. It is checked again in {next_check_in:.1f} s; whether it will be back by "
        "then is not known.",
        {"next_check_in_s": next_check_in},
        next_check_in,
        RetryKind.HINT,
        (
            NextStep(
                "wait_then_retry", "Wait retry_after_s and ask again; admission is not guaranteed."
            ),
            NextStep("report_upward", "If the work is urgent, tell the parent agent."),
        ),
        lost=lost,
    )
