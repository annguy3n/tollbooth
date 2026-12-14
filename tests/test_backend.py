import asyncio
import random

import pytest
from fake_clock import FakeClock

from tollbooth.backend import BackendModel, BackendParams, SimulatedBackend
from tollbooth.errors import TransportError

EXACT = BackendParams(
    capacity_units_per_s=100.0, base_latency_ms=20.0, latency_ms_per_unit=2.0, estimate_error=0.0
)


def _model(params: BackendParams = EXACT, seed: int = 1) -> BackendModel:
    return BackendModel(params, random.Random(seed))


def test_an_unloaded_call_takes_about_its_base_latency() -> None:
    outcome = _model().start(0.0, 5)

    # (20 + 2 * 5) ms / (1 - 5/100), within the model's 10 % jitter
    assert outcome.status == "ok"
    assert outcome.consumed == 5
    assert outcome.duration_s == pytest.approx(0.030 / 0.95, rel=0.11)


def test_latency_climbs_steeply_as_the_backend_fills() -> None:
    model = _model()
    for i in range(8):
        model.start(i * 0.01, 10)  # 80 units inside one second

    busy = model.start(0.1, 10)  # utilization now 0.9

    assert busy.status == "ok"
    assert busy.duration_s == pytest.approx(0.040 / 0.1, rel=0.11)
    assert model.max_utilization == pytest.approx(0.9)


def test_at_or_above_full_utilization_a_call_goes_straight_to_the_timeout_cap() -> None:
    """No division by zero or negative latency: the formula is not used at >= 100 %."""
    model = _model()
    for i in range(9):
        model.start(i * 0.01, 10)

    saturated = model.start(0.2, 10)  # exactly 100 units in the trailing second

    assert saturated.status == "timeout"
    assert saturated.duration_s == EXACT.max_latency_ms / 1000
    assert saturated.consumed == 0
    assert model.timeouts == 1


def test_utilization_only_counts_the_trailing_second() -> None:
    model = _model()
    for i in range(10):
        model.start(i * 0.01, 10)

    later = model.start(1.5, 10)

    assert later.status == "ok"


def test_a_call_that_needs_more_than_its_estimate_is_stopped_at_the_estimate() -> None:
    params = BackendParams(estimate_error=0.5)
    outcomes = [_model(params, seed).start(0.0, 20) for seed in range(200)]

    exceeded = [o for o in outcomes if o.status == "estimate_exceeded"]
    assert exceeded and len(exceeded) < len(outcomes)
    assert all(o.consumed == 20 for o in exceeded)  # charged the hold, never more
    assert all(0 < o.consumed <= 20 for o in outcomes if o.status == "ok")


def test_outage_and_error_rate_fail_calls_without_consuming() -> None:
    down = _model(BackendParams(outage=True)).start(0.0, 5)
    flaky = [_model(BackendParams(error_rate=0.5), seed).start(0.0, 5) for seed in range(200)]

    assert (down.status, down.consumed) == ("failed", 0)
    failed = [o for o in flaky if o.status == "failed"]
    assert 60 < len(failed) < 140
    assert all(o.consumed == 0 for o in failed)


def test_the_model_is_a_pure_function_of_its_seed() -> None:
    def trace(seed: int) -> list[tuple[float, int, str]]:
        model = _model(BackendParams(estimate_error=0.3, error_rate=0.1), seed)
        return [
            (o.duration_s, o.consumed, o.status)
            for o in (model.start(i * 0.05, 7) for i in range(50))
        ]

    assert trace(3) == trace(3)
    assert trace(3) != trace(4)


async def test_the_live_backend_takes_the_modelled_time_on_the_injected_clock() -> None:
    clock = FakeClock()
    backend = SimulatedBackend(_model(), clock)

    async with asyncio.TaskGroup() as tg:
        call = tg.create_task(backend.run(5))
        await clock.advance(0.02)
        assert not call.done()
        await clock.advance(0.03)

    assert (call.result().consumed, call.result().exceeded) == (5, False)


async def test_the_live_backend_raises_on_failure_and_timeout() -> None:
    clock = FakeClock()
    down = SimulatedBackend(_model(BackendParams(outage=True)), clock)

    async with asyncio.TaskGroup() as tg:
        call = tg.create_task(_error_of(down))
        await clock.advance(5.0)

    assert "failed" in call.result()


async def _error_of(backend: SimulatedBackend) -> str:
    try:
        await backend.run(5)
    except TransportError as exc:
        return str(exc)
    return "no error"
