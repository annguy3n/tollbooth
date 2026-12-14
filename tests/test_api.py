import asyncio
from collections.abc import AsyncIterator

import httpx
import pytest
from fake_clock import FakeClock

from tollbooth.api import _STATUS, RefusalOut, create_app
from tollbooth.backend import InstantBackend, Ran
from tollbooth.errors import TransportError
from tollbooth.gate import Limits
from tollbooth.refusals import Kind, RetryKind

AMPLE = Limits(limit_units_per_s=1e6, burst_units=1e6)  # capacity never binds


@pytest.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    transport = httpx.ASGITransport(
        app=create_app(clock=FakeClock(), backend=InstantBackend(), limits=AMPLE)
    )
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
    body = response.json()
    assert body["retry_after_s"] is None  # present and null: "do not wait" is information
    assert "retry_before_s" not in body and "lost_promise" not in body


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
    assert root.status_code == 200  # the dashboard: one static page, no build step
    assert root.headers["content-type"].startswith("text/html")
    assert "/v1/scenarios" in root.text and 'href="/docs"' in root.text
    schema = (await client.get("/openapi.json")).json()
    call_responses = schema["paths"]["/v1/tasks/{task_id}/calls"]["post"]["responses"]
    assert {"200", "409", "502"} <= set(call_responses)
    assert "RefusalOut" in schema["components"]["schemas"]


class _FailingBackend:
    async def run(self, cost: int) -> Ran:
        raise TransportError("connection reset")


async def test_backend_failure_is_a_502_refusal_and_charges_nothing() -> None:
    app = create_app(clock=FakeClock(), backend=_FailingBackend(), limits=AMPLE)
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


async def test_waiting_the_retry_after_gets_admitted_over_http() -> None:
    """I3 through the ASGI app: wait as told, resend the same request, get in."""
    clock = FakeClock()
    limits = Limits(limit_units_per_s=10.0, burst_units=2.0)
    app = create_app(clock=clock, backend=InstantBackend(), limits=limits)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_id = await _new_task(client, 1000)
        url = f"/v1/tasks/{task_id}/calls"
        assert (await client.post(url, json={"agent_id": "a", "cost": 2})).status_code == 200

        refused = await client.post(url, json={"agent_id": "b", "cost": 7})

        assert refused.status_code == 429
        refusal = RefusalOut.model_validate(refused.json())
        assert (refusal.kind, refusal.retry_after_kind) == ("rate_limited", RetryKind.PROMISE)
        assert refusal.retry_after_s == pytest.approx(1.0)
        assert refused.headers["retry-after"] == "1"
        assert refusal.retry_before_s == pytest.approx(1.0 + 15.0)  # slot plus default window
        body = refused.json()
        assert "lost_promise" not in body  # optional fields are omitted, not null
        assert "promise" not in body and "previous_promise" not in body
        assert body["next_steps"] == [
            {
                "action": "wait_then_retry",
                "detail": "Wait retry_after_s, then resend the same request; it will be admitted.",
            }
        ]

        for i in range(10):  # other traffic keeps arriving while b waits
            await client.post(url, json={"agent_id": f"crowd{i}", "cost": 3})
        early = await client.post(url, json={"agent_id": "b", "cost": 7})
        assert (early.status_code, early.json()["kind"]) == (429, "too_early")
        assert refusal.retry_after_s is not None
        await clock.advance(refusal.retry_after_s)

        admitted = await client.post(url, json={"agent_id": "b", "cost": 7})

        assert admitted.status_code == 200
        assert admitted.json()["consumed"] == 7


async def test_a_simultaneous_herd_gets_burst_now_and_distinct_slots_after() -> None:
    """Real asyncio interleaving in the FastAPI layer: 20 requests at the same instant."""
    limits = Limits(limit_units_per_s=10.0, burst_units=2.0)
    app = create_app(clock=FakeClock(), backend=InstantBackend(), limits=limits)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_id = await _new_task(client, 1000)
        url = f"/v1/tasks/{task_id}/calls"

        async with asyncio.TaskGroup() as tg:
            calls = [
                tg.create_task(client.post(url, json={"agent_id": f"a{i}", "cost": 1}))
                for i in range(20)
            ]

        responses = [c.result() for c in calls]
        waits = sorted(r.json()["retry_after_s"] for r in responses if r.status_code == 429)
        assert sum(r.status_code == 200 for r in responses) == 2  # the burst
        assert len(waits) == 18
        assert waits == pytest.approx([(i + 1) / 7 for i in range(18)], abs=2e-3)
        task = (await client.get(f"/v1/tasks/{task_id}")).json()
        assert (task["spent"], task["held"]) == (2, 18)


async def test_overloaded_and_too_large_have_their_own_status() -> None:
    limits = Limits(limit_units_per_s=10.0, burst_units=2.0, max_wait_s=3.0)
    app = create_app(clock=FakeClock(), backend=InstantBackend(), limits=limits)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_id = await _new_task(client, 1000)
        url = f"/v1/tasks/{task_id}/calls"
        await client.post(url, json={"agent_id": "a", "cost": 16})  # promised, slot to ~2.3 s

        overloaded = await client.post(url, json={"agent_id": "b", "cost": 16})
        too_large = await client.post(url, json={"agent_id": "c", "cost": 22})

        assert (overloaded.status_code, overloaded.json()["kind"]) == (429, "overloaded")
        assert "retry-after" not in overloaded.headers  # a hint, not a promise
        assert RefusalOut.model_validate(overloaded.json()).retry_after_kind is RetryKind.HINT
        assert (too_large.status_code, too_large.json()["kind"]) == (413, "cost_too_large")


async def test_reading_a_task_does_not_show_budget_held_by_an_expired_promise() -> None:
    clock = FakeClock()
    app = create_app(
        clock=clock,
        backend=InstantBackend(),
        limits=Limits(limit_units_per_s=10.0, burst_units=2.0),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_id = await _new_task(client, 100)
        url = f"/v1/tasks/{task_id}/calls"
        promised = await client.post(url, json={"agent_id": "a", "cost": 7})
        assert promised.status_code == 429
        assert (await client.get(f"/v1/tasks/{task_id}")).json()["held"] == 7

        await clock.advance(1.0 + 15.0 + 0.1)  # past the slot and its window; a never returns

        assert (await client.get(f"/v1/tasks/{task_id}")).json()["held"] == 0


class _OverrunningBackend:
    async def run(self, cost: int) -> Ran:
        return Ran(consumed=cost, exceeded=True)


async def test_estimate_exceeded_is_a_409_refusal() -> None:
    app = create_app(clock=FakeClock(), backend=_OverrunningBackend(), limits=AMPLE)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        task_id = await _new_task(client, 100)

        response = await client.post(
            f"/v1/tasks/{task_id}/calls", json={"agent_id": "a1", "cost": 30}
        )

        assert response.status_code == 409
        refusal = RefusalOut.model_validate(response.json())
        assert (refusal.kind, refusal.retry_after_kind) == ("estimate_exceeded", RetryKind.HINT)
        assert (await client.get(f"/v1/tasks/{task_id}")).json()["spent"] == 30


async def test_scenarios_run_over_http_and_repeat_exactly(client: httpx.AsyncClient) -> None:
    first = await client.post("/v1/scenarios/fanout/run", json={"seed": 7})
    again = await client.post("/v1/scenarios/fanout/run", json={"seed": 7})
    other = await client.post("/v1/scenarios/fanout/run", json={"seed": 8})

    assert first.status_code == 200
    body = first.json()
    assert body == again.json()  # I7: same seed, identical output
    assert body != other.json()
    assert (body["name"], body["seed"]) == ("fanout", 7)
    assert all(check["passed"] for check in body["checks"])
    assert {"id", "claim", "passed", "observed"} <= set(body["checks"][0])
    assert body["timeline"] and body["samples"]
    assert RefusalOut.model_validate(body["samples"][0])  # samples use the refusal schema


async def test_scenario_list_and_bad_requests(client: httpx.AsyncClient) -> None:
    listing = (await client.get("/v1/scenarios")).json()
    assert {"fanout", "herd"} <= {s["name"] for s in listing}
    assert all("params" in s and "description" in s for s in listing)

    unknown = await client.post("/v1/scenarios/nope/run", json={"seed": 1})
    too_big = await client.post(
        "/v1/scenarios/herd/run", json={"seed": 1, "params": {"agents": 10**9}}
    )
    small = await client.post("/v1/scenarios/herd/run", json={"seed": 1, "params": {"agents": 50}})

    assert unknown.status_code == 404
    assert too_big.status_code == 422
    assert (small.status_code, small.json()["summary"]["agents"]) == (200, 50)
    assert small.json()["baseline"] is not None


def test_every_refusal_kind_has_an_http_status() -> None:
    assert set(_STATUS) == set(Kind)
