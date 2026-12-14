"""HTTP surface: the trust boundary. Everything from outside is validated here."""

import math
import random
import threading
from dataclasses import asdict
from importlib import resources
from typing import Annotated, Literal

from fastapi import FastAPI, Path, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

from tollbooth.backend import Backend, BackendModel, BackendParams, SimulatedBackend
from tollbooth.clock import Clock, SystemClock
from tollbooth.errors import BadScenario, TaskLimitReached, TaskNotFound
from tollbooth.gate import Limits
from tollbooth.ledger import Caps, Ledger, TaskSnapshot
from tollbooth.refusals import Kind, LostPromise, Refusal, RetryKind
from tollbooth.scenarios import SCENARIOS, run_scenario
from tollbooth.service import Admission

MAX_UNITS = 1_000_000

_STATUS: dict[Kind, int] = {
    Kind.RATE_LIMITED: 429,
    Kind.TOO_EARLY: 429,
    Kind.CAPACITY_REDUCED: 429,
    Kind.OVERLOADED: 429,
    Kind.BUDGET_EXHAUSTED: 409,
    Kind.COST_TOO_LARGE: 413,
    Kind.BACKEND_FAILED: 502,
    Kind.BACKEND_UNAVAILABLE: 503,
    Kind.ESTIMATE_EXCEEDED: 409,
    Kind.TOO_MANY_AGENTS: 409,
    Kind.TOO_MANY_IN_FLIGHT: 429,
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
* **Bounded state.** The service is open, so it is capped: 1000 tasks (creating one more
  evicts the oldest idle task), 1000 agents per task (`too_many_agents` for a new one),
  100,000 agents across all tasks (one more evicts the oldest idle task), 500 backend calls
  at once (`too_many_in_flight`) and 2 scenario runs at once.
* **An outage block.** When half the backend calls of the last 10 s have failed, calls are
  refused with `backend_unavailable` and promises are withdrawn. One real call every 2 s
  checks the backend; the first that succeeds reopens.
* **A simulated backend.** Admitted calls run on a modelled database: 100 units/s of capacity,
  latency that climbs as it fills, and estimates that are sometimes too low (the call is then
  stopped at its estimate: `estimate_exceeded`).
* **A feedback loop.** The service is never told the backend's capacity. Once a second it looks
  at the latency of the calls it made: p99 above target cuts the limit to 0.7x, otherwise the
  limit grows by 1 unit/s.
* **Scenarios.** `POST /v1/scenarios/{name}/run` replays a stress case in simulated time from a
  seed and checks the design's success criteria. The same seed always gives the same result.

Try it: `POST /v1/tasks` with a small budget, then `POST /v1/tasks/{task_id}/calls` until the
budget runs out. Or run `POST /v1/scenarios/herd/run` with `{"seed": 1}`.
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
    retry_before_s: float | None = Field(
        default=None,
        description="Only with a promise: come back before this many seconds have passed.",
    )
    lost_promise: LostPromise | None = Field(
        default=None,
        description="Only when you held a promise that no longer stands. Reported once.",
    )


class ScenarioIn(BaseModel):
    seed: int = Field(default=1, ge=0, le=2**31 - 1)
    params: dict[str, float] = Field(
        default_factory=dict, description="Overrides; see `GET /v1/scenarios` for the ranges."
    )


class ParamOut(BaseModel):
    default: int
    low: int
    high: int
    description: str


class ScenarioInfoOut(BaseModel):
    name: str
    description: str
    params: dict[str, ParamOut]


class CheckOut(BaseModel):
    id: str = Field(description="The success criterion or invariant in DESIGN.md.")
    claim: str
    passed: bool
    observed: str


class BucketOut(BaseModel):
    t: float = Field(description="Start of this simulated second.")
    admitted_units: int
    refused_calls: int
    offered_units: int = Field(description="Asked for by new arrivals in this second.")
    completed_units: int = Field(description="Finished within 1 s on the backend.")
    limit_units_per_s: float = Field(description="The feedback loop's limit in this second.")
    spent_units: int | None = Field(
        description="The task's budget spent by the end of this second; null unless the "
        "scenario is about one task's budget."
    )
    held_units: int | None = Field(description="Reserved by promises and calls in flight.")
    remaining_units: int | None = Field(description="Budget neither spent nor reserved.")


class ScenarioOut(BaseModel):
    name: str
    seed: int
    params: dict[str, int]
    checks: list[CheckOut]
    summary: dict[str, float]
    refusals_by_kind: dict[str, int]
    timeline: list[BucketOut]
    samples: list[RefusalOut] = Field(description="The first refusal of each kind seen.")
    baseline: dict[str, float] | None = Field(
        description="The same run against something simpler, where the scenario has one."
    )
    baseline_name: str = Field(description="What the baseline is; empty when there is none.")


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


def _refusal_payload(refusal: Refusal) -> dict[str, object]:
    body = RefusalOut(
        kind=refusal.kind,
        message=refusal.message,
        numbers=refusal.numbers,
        retry_after_s=refusal.retry_after_s,
        retry_after_kind=refusal.retry_after_kind,
        next_steps=[NextStepOut(action=s.action, detail=s.detail) for s in refusal.next_steps],
        retry_before_s=refusal.retry_before_s,
        lost_promise=refusal.lost_promise,
    )
    payload = body.model_dump(mode="json")
    for optional in ("retry_before_s", "lost_promise"):  # omitted, not null, when not applicable
        if payload[optional] is None:
            del payload[optional]
    return payload


def _refusal_response(refusal: Refusal) -> JSONResponse:
    headers = {}
    if refusal.retry_after_kind is RetryKind.PROMISE and refusal.retry_after_s is not None:
        # Whole seconds, rounded up: still inside the promise window.
        headers["Retry-After"] = str(math.ceil(refusal.retry_after_s - 1e-9))
    return JSONResponse(
        _refusal_payload(refusal), status_code=_STATUS[refusal.kind], headers=headers
    )


def create_app(
    *,
    clock: Clock | None = None,
    backend: Backend | None = None,
    limits: Limits | None = None,
    rng: random.Random | None = None,
    caps: Caps | None = None,
) -> FastAPI:
    """Build the service. All state lives in this app instance; nothing is global."""
    clock = clock or SystemClock()
    if backend is None:
        backend = SimulatedBackend(BackendModel(BackendParams(), rng or random.Random()), clock)
    caps = caps or Caps()
    ledger = Ledger(caps)
    admission = Admission(ledger, backend, clock, limits=limits, max_in_flight=caps.max_in_flight)
    scenario_slots = threading.Semaphore(caps.max_scenario_runs)
    dashboard = resources.files("tollbooth").joinpath("dashboard.html").read_text(encoding="utf-8")
    app = FastAPI(title="Tollbooth", version="0.1.0", description=DESCRIPTION)
    not_found: dict[int | str, dict[str, object]] = {
        404: {"model": NotFoundOut, "description": "No task with this id."}
    }

    @app.exception_handler(TaskNotFound)
    async def task_not_found(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=404)

    @app.exception_handler(TaskLimitReached)
    async def task_limit_reached(request: Request, exc: Exception) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=503)

    @app.get("/", include_in_schema=False)
    async def root() -> HTMLResponse:
        return HTMLResponse(dashboard)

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
            409: {
                "model": RefusalOut,
                "description": "Refused: `budget_exhausted`, `too_many_agents`, or "
                "`estimate_exceeded` (the call ran, "
                "needed more than its estimate and was stopped there).",
            },
            413: {"model": RefusalOut, "description": "Refused: `cost_too_large`."},
            429: {
                "model": RefusalOut,
                "description": "Refused: `rate_limited`, `too_early`, `capacity_reduced` or "
                "`overloaded`. "
                "A `Retry-After` header is sent only when the retry is a promise.",
            },
            502: {"model": RefusalOut, "description": "Admitted, but the backend failed."},
            503: {
                "model": RefusalOut,
                "description": "Refused: `backend_unavailable`. The backend is failing and "
                "traffic is blocked until a health check succeeds.",
            },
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

    @app.get("/v1/scenarios", tags=["scenarios"], summary="List the scenarios")
    async def list_scenarios() -> list[ScenarioInfoOut]:
        return [
            ScenarioInfoOut(
                name=name,
                description=scenario.description,
                params={key: ParamOut(**asdict(param)) for key, param in scenario.params.items()},
            )
            for name, scenario in SCENARIOS.items()
        ]

    @app.post(
        "/v1/scenarios/{name}/run",
        tags=["scenarios"],
        summary="Run a scenario in simulated time",
        response_model=ScenarioOut,
        responses={404: {"model": NotFoundOut, "description": "No scenario with this name."}},
    )
    def run(name: str, body: ScenarioIn) -> JSONResponse:
        """Replays the scenario against the real admission core and a fresh simulated backend,
        separate from the live tasks. `checks` holds the success criteria it verified;
        `baseline`, when present, is the same run against a plain rate limiter. Not `async`:
        the run is CPU work, so it stays off the event loop."""
        if name not in SCENARIOS:
            return JSONResponse({"detail": f"unknown scenario {name!r}"}, status_code=404)
        if not scenario_slots.acquire(blocking=False):  # fail fast: never queue CPU work
            return JSONResponse(
                {"detail": "too many scenario runs at once; try again in a few seconds"},
                status_code=429,
            )
        try:
            result = run_scenario(name, body.seed, body.params)
        except BadScenario as exc:
            return JSONResponse({"detail": str(exc)}, status_code=422)
        finally:
            scenario_slots.release()
        return JSONResponse(
            {
                "name": result.name,
                "seed": result.seed,
                "params": result.params,
                "checks": [asdict(check) for check in result.checks],
                "summary": result.summary,
                "refusals_by_kind": result.refusals_by_kind,
                "timeline": [asdict(bucket) for bucket in result.timeline],
                "samples": [_refusal_payload(refusal) for refusal in result.samples],
                "baseline": result.baseline,
                "baseline_name": result.baseline_name,
            }
        )

    return app
