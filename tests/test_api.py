from collections.abc import AsyncIterator

import httpx
import pytest
from fake_clock import FakeClock

from tollbooth.api import RefusalOut, create_app
from tollbooth.errors import TransportError
from tollbooth.refusals import RetryKind


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(app=create_app(clock=FakeClock()))
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _new_task(client: httpx.AsyncClient, budget: int) -> str:
    response = await client.post("/v1/tasks", json={"budget": budget})
    assert response.status_code == 201
    task_id = response.json()["task_id"]
    assert isinstance(task_id, str)
    return task_id


async def test_admitted_call_is_charged_to_the_task(client: httpx.AsyncClient) -> None:
    task_id = await _new_task(client, 100)

    response = await client.post(f"/v1/tasks/{task_id}/calls", json={"agent_id": "a1", "cost": 30})

    assert response.status_code == 200
    body = response.json()
    assert body["admitted"] is True
    assert (body["cost"], body["consumed"]) == (30, 30)
    task = (await client.get(f"/v1/tasks/{task_id}")).json()
    assert task == {
        "task_id": task_id,
        "budget": 100,
        "spent": 30,
        "held": 0,
        "remaining": 70,
        "spent_by_agent": {"a1": 30},
    }


async def test_over_budget_call_gets_a_valid_refusal(client: httpx.AsyncClient) -> None:
    task_id = await _new_task(client, 50)
    await client.post(f"/v1/tasks/{task_id}/calls", json={"agent_id": "a1", "cost": 50})

    response = await client.post(f"/v1/tasks/{task_id}/calls", json={"agent_id": "a2", "cost": 5})

    assert response.status_code == 409
    assert "retry-after" not in response.headers
    refusal = RefusalOut.model_validate(response.json())  # I6: one schema for every refusal
    assert refusal.admitted is False
    assert refusal.kind == "budget_exhausted"
    assert "empty" in refusal.message
    assert refusal.numbers == {"cost": 5, "budget": 50, "spent": 50, "held": 0, "remaining": 0}
    assert (refusal.retry_after_kind, refusal.retry_after_s) == (RetryKind.NONE, None)
    assert len(refusal.next_steps) >= 1


async def test_unknown_task_is_404(client: httpx.AsyncClient) -> None:
    get = await client.get("/v1/tasks/t_missing")
    call = await client.post("/v1/tasks/t_missing/calls", json={"agent_id": "a1", "cost": 1})

    assert (get.status_code, call.status_code) == (404, 404)
    assert "t_missing" in get.json()["detail"]


@pytest.mark.parametrize(
    "payload",
    [
        {"agent_id": "a1", "cost": 0},
        {"agent_id": "a1", "cost": -3},
        {"agent_id": "a1", "cost": 1.5},
        {"agent_id": "", "cost": 1},
        {"agent_id": "x" * 65, "cost": 1},
        {"cost": 1},
    ],
)
async def test_bad_call_input_is_rejected(
    client: httpx.AsyncClient, payload: dict[str, object]
) -> None:
    task_id = await _new_task(client, 10)

    response = await client.post(f"/v1/tasks/{task_id}/calls", json=payload)

    assert response.status_code == 422
    assert (await client.get(f"/v1/tasks/{task_id}")).json()["spent"] == 0


@pytest.mark.parametrize("budget", [0, -1, 10**9, "lots"])
async def test_bad_budget_is_rejected(client: httpx.AsyncClient, budget: object) -> None:
    response = await client.post("/v1/tasks", json={"budget": budget})

    assert response.status_code == 422


async def test_docs_health_and_schema_are_served(client: httpx.AsyncClient) -> None:
    assert (await client.get("/healthz")).json() == {"status": "ok"}
    assert (await client.get("/docs")).status_code == 200
    root = await client.get("/")
    assert (root.status_code, root.headers["location"]) == (307, "/docs")
    schema = (await client.get("/openapi.json")).json()
    call_responses = schema["paths"]["/v1/tasks/{task_id}/calls"]["post"]["responses"]
    assert {"200", "409", "502"} <= set(call_responses)
    assert "RefusalOut" in schema["components"]["schemas"]


class _FailingBackend:
    async def run(self, cost: int) -> int:
        raise TransportError("connection reset")


async def test_backend_failure_is_a_502_refusal_and_charges_nothing() -> None:
    app = create_app(clock=FakeClock(), backend=_FailingBackend())
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_id = await _new_task(client, 100)

        response = await client.post(
            f"/v1/tasks/{task_id}/calls", json={"agent_id": "a1", "cost": 30}
        )

        assert response.status_code == 502
        refusal = RefusalOut.model_validate(response.json())
        assert (refusal.kind, refusal.retry_after_kind) == ("backend_failed", RetryKind.HINT)
        assert refusal.retry_after_s is not None
        task = (await client.get(f"/v1/tasks/{task_id}")).json()
        assert (task["spent"], task["held"]) == (0, 0)
