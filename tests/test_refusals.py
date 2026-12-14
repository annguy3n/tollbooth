import pytest

from tollbooth.refusals import Kind, NextStep, Refusal, RetryKind

STEP = (NextStep("report_upward", "Tell the parent agent."),)


def test_a_refusal_must_carry_numbers_and_next_steps() -> None:
    with pytest.raises(ValueError, match="numbers"):
        Refusal(Kind.BUDGET_EXHAUSTED, "m", {}, None, RetryKind.NONE, STEP)
    with pytest.raises(ValueError, match="next_steps"):
        Refusal(Kind.BUDGET_EXHAUSTED, "m", {"cost": 1}, None, RetryKind.NONE, ())


def test_retry_after_is_null_exactly_when_its_kind_is_none() -> None:
    """I6: a number without a kind, or a kind without a number, cannot be built."""
    with pytest.raises(ValueError, match="retry_after"):
        Refusal(Kind.BUDGET_EXHAUSTED, "m", {"cost": 1}, 2.0, RetryKind.NONE, STEP)
    with pytest.raises(ValueError, match="retry_after"):
        Refusal(Kind.BACKEND_FAILED, "m", {"cost": 1}, None, RetryKind.HINT, STEP)

    ok = Refusal(Kind.BACKEND_FAILED, "m", {"cost": 1}, 1.0, RetryKind.HINT, STEP)
    assert ok.retry_after_s == 1.0
