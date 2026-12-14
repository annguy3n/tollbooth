"""HTTP surface: the trust boundary. Everything from outside is validated here."""

import math
from typing import Annotated, Literal

from fastapi import FastAPI, Path, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import BaseModel, Field

from tollbooth.backend import Backend, InstantBackend
from tollbooth.clock import Clock, SystemClock
from tollbooth.errors import TaskNotFound
from tollbooth.gate import Limits
from tollbooth.ledger import Ledger, TaskSnapshot
from tollbooth.refusals import Kind, Refusal, RetryKind
from tollbooth.service import Admission

MAX_UNITS = 1_000_000

_STATUS: dict[Kind, int] = {
    Kind.RATE_LIMITED: 429,
    Kind.TOO_EARLY: 429,
    Kind.OVERLOADED: 429,
    Kind.BUDGET_EXHAUSTED: 409,
    Kind.COST_TOO_LARGE: 413,
    Kind.BACKEND_FAILED: 502,
}

DESCRIPTION = """
Admission control that agents can reason about.

* **Task-scoped budgets.** Create a task with a budget; every subagent calls under the same
  `task_id` and spends from the same ledger. A call is admitted only if
  `spent + held + cost <= budget`.
* **Promises.** When capacity is short the refusal has `retry_after_kind: promise`: a slot and
  the budget are reserved for you. Wait `retry_after_s`, resend the same request with the same
  `agent_id`, and it is admitted, whatever other traffic did in the meantime.
* **Refusals a model can act on.** Every refusal says why (`kind`), gives the numbers behind
  the decision, says what its `retry_after_s` is worth (`retry_after_kind`: `promise`, `hint`
  or `none`), and lists next steps.

Try it: `POST /v1/tasks` with a small budget, then `POST /v1/tasks/{task_id}/calls` until the
budget runs out.
"""


class TaskIn(BaseModel):
    budget: int = Field(gt=0, le=MAX_UNITS, description="Units all subagents of the task share.")


class TaskOut(BaseModel):
    task_id: str
    budget: int
    spent: int = Field(description="Units consumed by finished calls.")
    held: int = Field(description="Units reserved by calls still in flight.")
    remaining: int = Field(description="budget - spent - held")
    spent_by_agent: dict[str, int]


class CallIn(BaseModel):
    agent_id: str = Field(min_length=1, max_length=64, description="Which subagent is calling.")
    cost: int = Field(
        gt=0, le=MAX_UNITS, strict=True, description="Your estimate of the units the call needs."
    )


class AdmittedOut(BaseModel):
    admitted: Literal[True] = True
    agent_id: str
    cost: int
    consumed: int = Field(description="Units actually charged; never more than `cost`.")
    task: TaskOut


class NextStepOut(BaseModel):
    action: str
    detail: str
    after_s: float | None = None


class PromiseOut(BaseModel):
    id: str
    expires_in_s: float = Field(description="Come back before this many seconds have passed.")
    cost: int = Field(description="The promise covers a call of up to this cost.")


class PreviousPromiseOut(BaseModel):
    id: str
    outcome: str = Field(description="`expired` or `forfeited`.")
    late_by_s: float | None = None


class RefusalOut(BaseModel):
    admitted: Literal[False] = False
    kind: Kind = Field(description="Why the call was refused.")
    message: str
    numbers: dict[str, int | float] = Field(description="The figures behind the decision.")
    retry_after_s: float | None = Field(description="Null exactly when waiting will not help.")
    retry_after_kind: RetryKind = Field(
        description="`promise`: reserved for you. `hint`: an estimate. `none`: do not wait."
    )
    next_steps: list[NextStepOut] = Field(min_length=1)
    promise: PromiseOut | None = Field(
        default=None, description="Present exactly when `retry_after_kind` is `promise`."
    )
    previous_promise: PreviousPromiseOut | None = Field(
        default=None, description="A promise you held and lost, reported once."
    )


class NotFoundOut(BaseModel):
    detail: str


TaskId = Annotated[str, Path(max_length=64)]


def _task_out(task: TaskSnapshot) -> TaskOut:
    return TaskOut(
        task_id=task.task_id,
        budget=task.budget,
        spent=task.spent,
        held=task.held,
        remaining=task.remaining,
        spent_by_agent=task.spent_by_agent,
    )


def _refusal_response(refusal: Refusal) -> JSONResponse:
    body = RefusalOut(
        kind=refusal.kind,
        message=refusal.message,
        numbers=refusal.numbers,
        retry_after_s=refusal.retry_after_s,
        retry_after_kind=refusal.retry_after_kind,
        next_steps=[
            NextStepOut(action=s.action, detail=s.detail, after_s=s.after_s)
            for s in refusal.next_steps
        ],
    )
    headers = {}
    if refusal.promise is not None and refusal.retry_after_s is not None:
        body.promise = PromiseOut(
            id=refusal.promise.id,
            expires_in_s=refusal.promise.expires_in_s,
            cost=refusal.promise.cost,
        )
        # Whole seconds, rounded up: still inside the promise window.
        headers["Retry-After"] = str(math.ceil(refusal.retry_after_s - 1e-9))
    if refusal.previous_promise is not None:
        body.previous_promise = PreviousPromiseOut(
            id=refusal.previous_promise.id,
            outcome=refusal.previous_promise.outcome,
            late_by_s=refusal.previous_promise.late_by_s,
        )
    return JSONResponse(
        body.model_dump(mode="json"), status_code=_STATUS[refusal.kind], headers=headers
    )


def create_app(
    *, clock: Clock | None = None, backend: Backend | None = None, limits: Limits | None = None
) -> FastAPI:
    """Build the service. All state lives in this app instance; nothing is global."""
    ledger = Ledger()
    admission = Admission(
        ledger, backend or InstantBackend(), clock or SystemClock(), limits=limits
    )
    app = FastAPI(title="Tollbooth", version="0.1.0", description=DESCRIPTION)
    not_found: dict[int | str, dict[str, object]] = {
        404: {"model": NotFoundOut, "description": "No task with this id."}
    }

    @app.exception_handler(TaskNotFound)
    async def task_not_found(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.get("/", include_in_schema=False)
    async def root() -> RedirectResponse:
        return RedirectResponse("/docs")

    @app.get("/healthz", tags=["service"])
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/tasks", status_code=201, tags=["tasks"], summary="Create a task with a budget")
    async def create_task(body: TaskIn) -> TaskOut:
        return _task_out(ledger.create(body.budget))

    @app.get(
        "/v1/tasks/{task_id}", tags=["tasks"], summary="Read a task's ledger", responses=not_found
    )
    async def read_task(task_id: TaskId) -> TaskOut:
        return _task_out(admission.task(task_id))

    @app.post(
        "/v1/tasks/{task_id}/calls",
        tags=["calls"],
        summary="Ask to run one call under a task",
        response_model=AdmittedOut,
        responses={
            **not_found,
            409: {"model": RefusalOut, "description": "Refused: `budget_exhausted`."},
            413: {"model": RefusalOut, "description": "Refused: `cost_too_large`."},
            429: {
                "model": RefusalOut,
                "description": "Refused: `rate_limited`, `too_early` or `overloaded`. "
                "A `Retry-After` header is sent only when the retry is a promise.",
            },
            502: {"model": RefusalOut, "description": "Admitted, but the backend failed."},
        },
    )
    async def call(task_id: TaskId, body: CallIn) -> Response | AdmittedOut:
        """The single admission point. An admitted call runs on the backend and is settled
        before this returns; a refused call gets a refusal body, never a bare status."""
        result = await admission.call(task_id, body.agent_id, body.cost)
        if isinstance(result, Refusal):
            return _refusal_response(result)
        return AdmittedOut(
            agent_id=result.agent_id,
            cost=result.cost,
            consumed=result.consumed,
            task=_task_out(result.task),
        )

    return app
