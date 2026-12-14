import random

import pytest

from tollbooth.errors import TaskNotFound, UnknownHold
from tollbooth.ledger import BudgetRefused, Hold, Ledger


def test_reserve_within_budget_holds_the_cost() -> None:
    ledger = Ledger()
    task = ledger.create(budget=100)

    hold = ledger.reserve(task.task_id, "a1", 30)

    assert isinstance(hold, Hold)
    snap = ledger.snapshot(task.task_id)
    assert (snap.spent, snap.held, snap.remaining) == (0, 30, 70)


def test_reserve_is_strict_at_the_budget_line() -> None:
    ledger = Ledger()
    task = ledger.create(budget=10)
    assert isinstance(ledger.reserve(task.task_id, "a1", 7), Hold)

    refused = ledger.reserve(task.task_id, "a2", 4)  # 7 held + 4 > 10

    assert isinstance(refused, BudgetRefused)
    assert (refused.cost, refused.task.held, refused.task.remaining) == (4, 7, 3)
    assert isinstance(ledger.reserve(task.task_id, "a2", 3), Hold)  # exactly to the line


def test_settle_charges_consumption_and_refunds_the_rest() -> None:
    ledger = Ledger()
    task = ledger.create(budget=100)
    hold = ledger.reserve(task.task_id, "a1", 30)
    assert isinstance(hold, Hold)

    ledger.settle(hold, consumed=12)

    snap = ledger.snapshot(task.task_id)
    assert (snap.spent, snap.held, snap.remaining) == (12, 0, 88)
    assert snap.spent_by_agent == {"a1": 12}


def test_a_hold_is_released_exactly_once() -> None:
    ledger = Ledger()
    task = ledger.create(budget=100)
    hold = ledger.reserve(task.task_id, "a1", 30)
    assert isinstance(hold, Hold)
    ledger.settle(hold, consumed=30)

    with pytest.raises(UnknownHold):
        ledger.settle(hold, consumed=0)

    assert ledger.snapshot(task.task_id).spent == 30


def test_a_call_cannot_be_charged_more_than_its_hold() -> None:
    ledger = Ledger()
    task = ledger.create(budget=100)
    hold = ledger.reserve(task.task_id, "a1", 30)
    assert isinstance(hold, Hold)

    with pytest.raises(ValueError, match="consumed"):
        ledger.settle(hold, consumed=31)

    assert ledger.snapshot(task.task_id).held == 30  # the bad settle changed nothing


def test_misuse_is_rejected() -> None:
    ledger = Ledger()
    task = ledger.create(budget=100)

    with pytest.raises(ValueError, match="budget"):
        ledger.create(budget=0)
    with pytest.raises(ValueError, match="cost"):
        ledger.reserve(task.task_id, "a1", 0)
    with pytest.raises(TaskNotFound):
        ledger.reserve("t_missing", "a1", 1)
    with pytest.raises(TaskNotFound):
        ledger.snapshot("t_missing")


@pytest.mark.parametrize("seed", range(200))
def test_budget_bound_and_conservation_under_random_interleavings(seed: int) -> None:
    """I1 and I2: 50 subagents reserve and settle in a random order against one budget."""
    rng = random.Random(seed)
    ledger = Ledger()
    budget = 1000
    task_id = ledger.create(budget).task_id
    open_holds: list[Hold] = []
    charged = 0

    for _ in range(400):
        if open_holds and rng.random() < 0.45:
            hold = open_holds.pop(rng.randrange(len(open_holds)))
            consumed = rng.randint(0, hold.cost)
            ledger.settle(hold, consumed)
            charged += consumed
        else:
            result = ledger.reserve(task_id, f"a{rng.randrange(50)}", rng.randint(1, 60))
            if isinstance(result, Hold):
                open_holds.append(result)
        snap = ledger.snapshot(task_id)
        assert snap.spent + snap.held <= budget
        assert snap.held == sum(h.cost for h in open_holds)
        assert snap.spent == charged == sum(snap.spent_by_agent.values())

    for hold in open_holds:
        ledger.settle(hold, hold.cost)
    final = ledger.snapshot(task_id)
    assert final.held == 0  # nothing reserved is stuck at the end
    assert final.spent <= budget
