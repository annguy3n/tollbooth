import pytest

from tollbooth.controller import Controller, LoopParams

PARAMS = LoopParams(target_p99_ms=220.0)


def _window(
    loop: Controller, start: float, latency_ms: float, calls: int = 60, end: float | None = None
) -> float:
    """One evaluation window of `calls` one-unit calls that each took `latency_ms`."""
    loop.advance(start)
    for _ in range(calls):
        loop.admitted(1)
        loop.completed(latency_ms / 1000)
    return loop.advance(start + 1.0 if end is None else end)


def test_slow_calls_cut_the_limit_to_seven_tenths() -> None:
    assert _window(Controller(PARAMS, 100.0), 0.0, latency_ms=500) == pytest.approx(70.0)


def test_fast_calls_under_load_add_one() -> None:
    assert _window(Controller(PARAMS, 100.0), 0.0, latency_ms=30) == pytest.approx(101.0)


def test_the_limit_does_not_grow_while_half_of_it_or_less_is_used() -> None:
    """Otherwise an idle system climbs without bound and the next burst overloads the backend."""
    assert _window(Controller(PARAMS, 100.0), 0.0, latency_ms=30, calls=50) == 100.0


def test_the_window_after_a_cut_is_skipped() -> None:
    """Calls admitted before the cut are still finishing; they must not cause a second cut."""
    loop = Controller(PARAMS, 100.0)

    assert _window(loop, 0.0, latency_ms=500) == pytest.approx(70.0)
    assert _window(loop, 1.0, latency_ms=500) == pytest.approx(70.0)
    assert _window(loop, 2.0, latency_ms=500) == pytest.approx(49.0)


def test_a_window_with_too_few_calls_changes_nothing() -> None:
    assert _window(Controller(PARAMS, 100.0), 0.0, latency_ms=500, calls=9) == 100.0


def test_nothing_is_decided_before_the_window_ends() -> None:
    assert _window(Controller(PARAMS, 100.0), 0.0, latency_ms=500, end=0.9) == 100.0


def test_the_limit_never_goes_below_its_floor() -> None:
    loop = Controller(LoopParams(target_p99_ms=220.0, min_limit_units_per_s=60.0), 80.0)

    assert _window(loop, 0.0, latency_ms=500) == 60.0


@pytest.mark.parametrize(("slow_calls", "expected"), [(1, 101.0), (2, 70.0)])
def test_the_decision_is_on_the_99th_percentile(slow_calls: int, expected: float) -> None:
    loop = Controller(PARAMS, 100.0)
    loop.advance(0.0)
    for i in range(100):
        loop.admitted(1)
        loop.completed(0.5 if i < slow_calls else 0.03)

    assert loop.advance(1.0) == pytest.approx(expected)


def test_bad_parameters_are_rejected() -> None:
    with pytest.raises(ValueError, match="cut_factor"):
        LoopParams(cut_factor=1.5)
    with pytest.raises(ValueError, match="positive"):
        LoopParams(target_p99_ms=0)
