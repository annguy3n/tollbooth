import heapq
import random

import pytest

from tollbooth.gate import Gate, Limits
from tollbooth.ledger import Hold, Ledger
from tollbooth.refusals import Kind, LostPromise, Refusal, RetryKind

# limit 10 units/s, promise lane quoted at 0.7 * 10 = 7 units/s, burst 2.
LIMITS = Limits(limit_units_per_s=10.0, burst_units=2.0, max_wait_s=30.0, promise_window_s=5.0)


def _gate(budget: int = 10_000, limits: Limits = LIMITS) -> tuple[Gate, Ledger, str]:
    ledger = Ledger()
    return Gate(ledger, limits), ledger, ledger.create(budget).task_id


def _refused(result: Hold | Refusal) -> Refusal:
    assert isinstance(result, Refusal)
    return result


def test_calls_within_the_burst_run_now() -> None:
    gate, _, task = _gate()

    assert isinstance(gate.decide(0.0, task, "a", 1), Hold)
    assert isinstance(gate.decide(0.0, task, "b", 1), Hold)


def test_beyond_the_burst_the_caller_gets_a_promise() -> None:
    gate, ledger, task = _gate()
    gate.decide(0.0, task, "a", 2)

    refusal = _refused(gate.decide(0.0, task, "b", 7))

    assert refusal.kind is Kind.RATE_LIMITED
    assert refusal.retry_after_kind is RetryKind.PROMISE
    assert refusal.retry_after_s == pytest.approx(1.0)  # 7 units at 7 units/s
    assert refusal.retry_before_s == pytest.approx(6.0)  # the slot plus the 5 s window
    assert refusal.lost_promise is None
    assert refusal.numbers["limit_units_per_s"] == 10.0
    assert refusal.numbers["queued_units_ahead"] == 0
    assert "earlier callers" not in refusal.message  # nobody is ahead; say what is true
    assert "7 units" in refusal.message and "0 are available" in refusal.message
    assert [s.action for s in refusal.next_steps] == ["wait_then_retry"]
    assert ledger.snapshot(task).held == 2 + 7  # the promise holds its budget too


def test_promises_queue_one_after_another() -> None:
    gate, _, task = _gate()
    gate.decide(0.0, task, "a", 2)

    first = _refused(gate.decide(0.0, task, "b", 7))
    second = _refused(gate.decide(0.0, task, "c", 14))

    assert first.retry_after_s == pytest.approx(1.0)
    assert second.retry_after_s == pytest.approx(3.0)  # behind b: 1 s + 14 / 7
    assert second.numbers["queued_units_ahead"] == 7
    assert "7 units are queued ahead" in second.message


def test_waiting_the_retry_after_gets_you_in_despite_other_traffic() -> None:
    """I3: the promise is kept whatever arrived in the meantime."""
    gate, _, task = _gate()
    gate.decide(0.0, task, "a", 2)
    promised = _refused(gate.decide(0.0, task, "b", 7))
    assert promised.retry_after_s is not None
    for i in range(50):  # a crowd arrives while b waits
        gate.decide(0.5, task, f"crowd{i}", 3)

    result = gate.decide(promised.retry_after_s, task, "b", 7)

    assert isinstance(result, Hold)
    assert result.cost == 7


def test_coming_back_early_keeps_the_same_promise() -> None:
    gate, _, task = _gate()
    gate.decide(0.0, task, "a", 2)
    promised = _refused(gate.decide(0.0, task, "b", 7))
    behind = _refused(gate.decide(0.0, task, "c", 7))

    early = _refused(gate.decide(0.4, task, "b", 7))

    assert early.kind is Kind.TOO_EARLY
    assert early.retry_after_kind is RetryKind.PROMISE
    assert early.retry_after_s == pytest.approx(0.6)
    assert early.retry_before_s is not None and promised.retry_before_s is not None
    assert early.retry_before_s == pytest.approx(promised.retry_before_s - 0.4)  # same deadline
    # No second slot was taken: the next caller queues right behind c, not behind a duplicate.
    assert behind.retry_after_s == pytest.approx(2.0)
    assert _refused(gate.decide(0.4, task, "d", 7)).retry_after_s == pytest.approx(3.0 - 0.4)
    assert isinstance(gate.decide(1.0, task, "b", 7), Hold)


def test_a_promise_can_be_redeemed_until_its_window_closes() -> None:
    gate, _, task = _gate()
    gate.decide(0.0, task, "a", 2)
    gate.decide(0.0, task, "b", 7)

    assert isinstance(gate.decide(5.99, task, "b", 7), Hold)  # 1.0 + 5.0 window


def test_coming_back_late_is_a_new_request_and_says_the_promise_expired() -> None:
    gate, ledger, task = _gate(limits=Limits(10.0, 2.0, 30.0, 5.0))
    gate.decide(0.0, task, "a", 2)
    promised = _refused(gate.decide(0.0, task, "b", 7))
    assert ledger.snapshot(task).held == 9

    gate.decide(8.0, task, "a", 2)  # any later operation sweeps the expired promise
    assert ledger.snapshot(task).held == 2 + 2  # b's budget hold was released
    late = _refused(gate.decide(8.0, task, "b", 7))

    assert late.kind is Kind.RATE_LIMITED
    assert promised.lost_promise is None
    assert late.lost_promise is LostPromise.EXPIRED
    assert late.numbers["late_by_s"] == pytest.approx(2.0)
    assert "expired" in late.message
    assert late.retry_after_kind is RetryKind.PROMISE  # and a new slot is reserved
    again = _refused(gate.decide(8.1, task, "b", 7))
    assert again.lost_promise is None  # reported once


def test_asking_for_more_than_promised_forfeits_the_promise() -> None:
    gate, ledger, task = _gate()
    gate.decide(0.0, task, "a", 2)
    promised = _refused(gate.decide(0.0, task, "b", 7))

    bigger = _refused(gate.decide(1.0, task, "b", 14))

    assert bigger.kind is Kind.RATE_LIMITED
    assert promised.lost_promise is None
    assert bigger.lost_promise is LostPromise.FORFEITED
    assert "late_by_s" not in bigger.numbers
    assert ledger.snapshot(task).held == 2 + 14  # the old 7 was released


def test_a_promise_redeemed_for_less_holds_only_what_was_asked() -> None:
    gate, ledger, task = _gate()
    gate.decide(0.0, task, "a", 2)
    gate.decide(0.0, task, "b", 7)

    hold = gate.decide(1.0, task, "b", 4)

    assert isinstance(hold, Hold)
    assert hold.cost == 4
    assert ledger.snapshot(task).held == 2 + 4


def test_a_promise_protects_its_budget_from_siblings() -> None:
    gate, _, task = _gate(budget=10)
    gate.decide(0.0, task, "a", 2)
    gate.decide(0.0, task, "b", 7)  # promised: 7 of the remaining 8 are held for b

    sibling = _refused(gate.decide(0.5, task, "c", 2))
    assert sibling.kind is Kind.BUDGET_EXHAUSTED
    assert isinstance(gate.decide(1.0, task, "b", 7), Hold)


def test_no_promise_past_the_max_wait() -> None:
    gate, ledger, task = _gate(limits=Limits(10.0, 2.0, max_wait_s=3.0, promise_window_s=5.0))
    gate.decide(0.0, task, "a", 2)
    gate.decide(0.0, task, "b", 14)  # slot ends at 2.0 s

    refusal = _refused(gate.decide(0.0, task, "c", 14))  # would end at 4.0 s > 3.0

    assert refusal.kind is Kind.OVERLOADED
    assert refusal.retry_after_kind is RetryKind.HINT
    assert refusal.retry_after_s == pytest.approx(1.0)  # when the wait would fit again
    assert refusal.retry_before_s is None
    assert refusal.numbers["max_wait_s"] == 3.0
    assert ledger.snapshot(task).held == 2 + 14  # nothing held for c


def test_a_cost_no_promise_could_ever_cover_is_refused_outright() -> None:
    gate, ledger, task = _gate(limits=Limits(10.0, 2.0, max_wait_s=3.0, promise_window_s=5.0))

    refusal = _refused(gate.decide(0.0, task, "a", 22))  # 0.7 * 10 * 3 = 21 at most

    assert refusal.kind is Kind.COST_TOO_LARGE
    assert (refusal.retry_after_kind, refusal.retry_after_s) == (RetryKind.NONE, None)
    assert refusal.numbers == {"cost": 22, "max_cost": 21}
    assert ledger.snapshot(task).held == 0


def test_the_immediate_lane_gets_only_what_the_promise_lane_leaves() -> None:
    """While a queue exists the immediate lane refills at limit - lane rate = 3 units/s."""
    gate, _, task = _gate(limits=Limits(10.0, 6.0, 30.0, 5.0))
    gate.decide(0.0, task, "a", 6)  # empties the bucket
    gate.decide(0.0, task, "b", 70)  # promise lane busy for 10 s

    assert isinstance(gate.decide(1.0, task, "c", 3), Hold)  # 1 s * 3 units/s
    assert isinstance(gate.decide(1.0, task, "d", 1), Refusal)  # nothing left


def test_with_no_queue_the_immediate_lane_refills_at_the_full_limit() -> None:
    gate, _, task = _gate(limits=Limits(10.0, 6.0, 30.0, 5.0))
    gate.decide(0.0, task, "a", 6)

    assert isinstance(gate.decide(0.5, task, "b", 5), Hold)  # 0.5 s * 10 units/s


@pytest.mark.parametrize("seed", range(200))
def test_promises_are_kept_and_the_limit_is_never_handed_out_twice(seed: int) -> None:
    """I3 and I5 on a heap-based event loop: 3x overload, every waiter returns on time.

    Every on-time return is admitted, and admissions in any 1 s window stay within
    burst + limit * 1 s (plus one call, whose slot may have started before the window).
    """
    rng = random.Random(seed)
    limits = Limits(limit_units_per_s=20.0, burst_units=3.0, max_wait_s=4.0, promise_window_s=2.0)
    gate, ledger, task = _gate(budget=10**9, limits=limits)
    events: list[tuple[float, int, str, int]] = []  # (time, seq, agent, cost)
    seq = 0
    t = 0.0
    while t < 20.0:
        t += rng.expovariate(60.0 / 2.5)  # mean cost 2.5 -> 60 units/s = 3x the limit
        seq += 1
        heapq.heappush(events, (t, seq, f"a{seq}", rng.randint(1, 4)))
    admitted: list[tuple[float, int]] = []
    returning: set[str] = set()

    while events:
        now, _, agent, cost = heapq.heappop(events)
        result = gate.decide(now, task, agent, cost)
        if isinstance(result, Hold):
            admitted.append((now, cost))
            ledger.settle(result, cost)
            continue
        assert agent not in returning, f"{agent} waited its retry_after and got {result.kind}"
        if result.retry_after_kind is RetryKind.PROMISE:
            assert result.retry_after_s is not None
            returning.add(agent)
            seq += 1
            heapq.heappush(events, (now + result.retry_after_s, seq, agent, cost))

    assert returning, "the scenario must actually exercise promises"
    assert ledger.snapshot(task).held == 0
    lo = 0
    in_window = 0
    for when, cost in admitted:  # sliding 1 s window ending at each admission
        in_window += cost
        while admitted[lo][0] < when - 1.0:
            in_window -= admitted[lo][1]
            lo += 1
        assert in_window <= 3.0 + 20.0 * 1.0 + 4 + 1e-6


@pytest.mark.parametrize(
    "kwargs",
    [{"limit_units_per_s": 0.0}, {"burst_units": -1.0}, {"max_wait_s": 0.0}, {"headroom": 1.5}],
)
def test_nonsense_limits_are_rejected(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError, match="must be"):
        Limits(**kwargs)


def test_a_new_limit_applies_to_new_promises_and_breaks_no_existing_one() -> None:
    """I5: promises are quoted at 0.7 x the limit, so one cut leaves them intact."""
    gate, _, task = _gate()
    gate.decide(0.0, task, "a", 2)
    before = _refused(gate.decide(0.0, task, "b", 7))

    gate.set_limit(0.0, 7.0)  # one cut: 0.7 x the old limit
    after = _refused(gate.decide(0.0, task, "c", 7))

    assert gate.limit == 7.0
    assert before.retry_after_s == pytest.approx(1.0)
    assert after.retry_after_s == pytest.approx(1.0 + 7 / 4.9)  # behind b, at 0.7 x 7 units/s
    assert after.numbers["limit_units_per_s"] == 7.0
    assert isinstance(gate.decide(1.0, task, "b", 7), Hold)


def test_expired_promises_are_swept_in_any_order_of_expiry() -> None:
    gate, ledger, task = _gate()
    gate.decide(0.0, task, "a", 2)
    for agent in ("b", "c", "d"):
        gate.decide(0.0, task, agent, 7)  # slots end at 1, 2 and 3 s; windows close 5 s later
    assert isinstance(gate.decide(2.0, task, "c", 7), Hold)  # c redeems; b and d never return

    gate.sweep(6.5)
    assert ledger.snapshot(task).held == 2 + 7 + 7  # a and c running, d still promised
    gate.sweep(8.5)
    assert ledger.snapshot(task).held == 2 + 7
    late = _refused(gate.decide(8.5, task, "b", 7))
    assert late.lost_promise is LostPromise.EXPIRED


def _two_promises(limits: Limits = LIMITS) -> tuple[Gate, Ledger, str]:
    """a runs on the burst; b is promised the slot ending at 1 s and c the one ending at 2 s."""
    gate, ledger, task = _gate(limits=limits)
    gate.decide(0.0, task, "a", 2)
    gate.decide(0.0, task, "b", 7)
    gate.decide(0.0, task, "c", 7)
    return gate, ledger, task


def test_a_cut_deeper_than_the_headroom_moves_promises_and_says_so() -> None:
    """I4: the owner learns on its next contact, with a new time that is again a promise."""
    gate, ledger, task = _two_promises()

    gate.set_limit(0.0, 4.9)  # two cuts' worth: 7 units now take 7 / 4.9 s each
    told = _refused(gate.decide(1.0, task, "b", 7))  # b comes back at its old time

    assert told.kind is Kind.CAPACITY_REDUCED
    assert told.retry_after_kind is RetryKind.PROMISE
    assert told.retry_after_s == pytest.approx(7 / 4.9 - 1.0)
    assert told.retry_before_s == pytest.approx(7 / 4.9 - 1.0 + 5.0)
    assert told.numbers["times_rescheduled"] == 1
    assert told.numbers["limit_units_per_s"] == 4.9
    assert ledger.snapshot(task).held == 2 + 7 + 7  # nothing was released
    assert _refused(gate.decide(1.1, task, "b", 7)).kind is Kind.TOO_EARLY  # told once
    assert isinstance(gate.decide(7 / 4.9, task, "b", 7), Hold)
    # c kept its place in line behind b and is admitted at its new time without a detour.
    assert _refused(gate.decide(2.0, task, "c", 7)).retry_after_s == pytest.approx(14 / 4.9 - 2.0)
    assert isinstance(gate.decide(14 / 4.9, task, "c", 7), Hold)


def test_one_cut_and_a_raise_move_nothing() -> None:
    gate, _, task = _two_promises()

    gate.set_limit(0.0, 7.0)  # one cut: exactly what the headroom covers
    gate.set_limit(0.0, 12.0)

    assert _refused(gate.decide(0.5, task, "b", 7)).kind is Kind.TOO_EARLY
    assert isinstance(gate.decide(1.0, task, "b", 7), Hold)
    assert isinstance(gate.decide(2.0, task, "c", 7), Hold)


def test_a_moved_promise_expires_at_its_new_time_not_its_old_one() -> None:
    gate, ledger, task = _two_promises()
    gate.set_limit(0.0, 4.9)  # b: slot now ends at 1.43 s, window closes at 6.43 s

    gate.sweep(6.2)  # past the old expiry of 6 s
    assert ledger.snapshot(task).held == 2 + 7 + 7
    gate.sweep(6.6)
    assert ledger.snapshot(task).held == 2 + 7


def test_a_promise_that_cannot_be_kept_within_the_longest_wait_is_revoked() -> None:
    gate, ledger, task = _two_promises(Limits(10.0, 2.0, max_wait_s=3.0, promise_window_s=5.0))

    gate.set_limit(0.0, 1.0)  # 7 units would now take 7 s: past the 3 s cap
    assert ledger.snapshot(task).held == 2  # both holds were released at once
    back = _refused(gate.decide(1.0, task, "b", 2))

    assert back.lost_promise is LostPromise.REVOKED
    assert "limit was cut" in back.message
    assert back.retry_after_kind is RetryKind.PROMISE  # it queues again, for what now fits


def test_each_reschedule_is_counted() -> None:
    gate, _, task = _two_promises()
    gate.set_limit(0.0, 4.9)
    gate.set_limit(0.0, 3.5)

    told = _refused(gate.decide(1.0, task, "b", 7))

    assert told.numbers["times_rescheduled"] == 2
    assert [s.action for s in told.next_steps] == [
        "wait_then_retry",
        "narrow_query",
        "report_upward",
    ]
