Stage: prototype

Status: FINAL, confirmed by the owner on 2026-12-14, including the review fixes. Lines marked
**[decided]** record the owner's answers.

# Tollbooth: agent-aware admission control

**Goal.** An admission controller in front of a (simulated) database that agents can reason
about: budgets are scoped to a task and shared by its subagents, a `retry_after` says what kind
of commitment it is, and every refusal carries a kind, numbers and next steps.
**Success.** 50 subagents cannot overspend a shared budget; 1000 agents told when to come back
are all let in on the first try without overloading the backend; at 3x load the backend still
does useful work at 65 % of its capacity; brownouts and outages never break a promise silently.
All of it is checkable from a browser at a public URL.
**Slice 1 proves** that a hosted URL is live inside the first 90 minutes, serving a real (thin)
admission decision.

## Goal & non-goals

Goals

- Task-scoped budgets: one ledger per task, shared by every subagent of the task.
- Promises: capacity (and budget) is set aside when a guaranteed `retry_after` is issued.
- Predictable degradation: the controller finds the backend's limit by itself, and when it has
  to cut, a stated rule decides which promises move and each affected client gets the reason.
- Refusals a model can act on: a closed set of kinds, the numbers behind the decision, next steps.
- Reviewable from a browser: dashboard, `/docs`, seeded scenarios in simulated time.

Non-goals

- A real database or a real MCP server. The backend is simulated, with visible parameters.
- More than one process. State is in memory in one instance; a restart loses it.
- Accounts, tenants, API keys, billing. The service is public and open **[decided]**.
- Measuring whether a model behaves better with these refusals (no LLM in the loop).
- Fairness between tasks, and durable storage (see Later).

## Success criteria

The owner's **[decided]**, each with the scenario and measurement that decides it. Scenarios run
in simulated time over 200 seeds unless noted.

| | Criterion | Measured by |
|---|---|---|
| S1 | Even with 50 subagents calling against the same 1000-unit budget at once: (a) total spend never goes over by more than one call's estimate error; (b) no reserved budget is stuck at the end; (c) when the budget is empty, the refusal says the budget is empty. | `fanout`: (a) max of `spent - budget` over the run is <= the largest single estimate error (the design gives 0, see I1); (b) `held == 0` once every call has finished; (c) every refusal after exhaustion has kind `budget_exhausted` and states budget, spent, held, remaining. |
| S2 | If 1000 agents hit the system at the same time and are told when to come back: (a) the backend is never overloaded; (b) 100 % of the agents that wait are let in on the first try. | `herd`: (a) backend utilization never exceeds 100 % in any 1 s window and no backend call times out; (b) of agents that return inside their window, the share admitted on that first return is exactly 100 %. |
| S3 | At 3x the traffic the backend can handle, requests still complete within 1 s at more than 65 % of capacity. | `overload`: after warm-up, units completed per second by calls that took <= 1 s on the backend is > 65 % of the backend's true capacity. Time spent waiting on a `retry_after` is not counted. Measured with clients that wait as told **[decided 2026-12-14]**; see the no-show risk below. |
| S4 | Handles: (a) backend brownout: never silently break a promise; may cut the traffic limit. (b) backend outage: if half the calls fail over 10 s, block traffic; reopen at the first successful check. (c) service storage going down gracefully. | `brownout`: silent refusals of waiting clients = 0, and the limit ends below the new capacity. `outage`: traffic is blocked within 10 s of the failure rate reaching 50 %, and resumes after the first successful check. (c) is deferred to Later; the policy when it comes is fail closed **[decided]**. |
| S5 | Refusals a model can act on: kind, numbers, next steps. | Every refusal from the admission endpoint validates against one schema (I6). |
| S6 | Hosted at a public URL; nothing to install. | Dashboard and `/docs` load in a browser; a scenario run twice with the same seed returns identical results. |

## Assumptions

The owner's, in the owner's words, each with how this prototype treats it.

| | Assumption | Status |
|---|---|---|
| A1 | A hosted URL can be live within the first 90 minutes | **Confirmed (2026-12-14).** A spike container was live on Render's free tier 38 s after the service was created, and slice 1's real app was serving `/docs` and a `budget_exhausted` refusal at the public URL minutes after the slice started, well inside the 90. |
| A2 | The simulated backend is a fair model of a real one under load | **Accepted by the owner as modelled below; not confirmable here.** Parameters are visible so a reviewer can judge. |
| A3 | Models act on structured refusals better than on bare errors (429) | **Supported by a small spike, not confirmed.** Haiku and Sonnet subagents, 6 one-shot situations, 2 runs each: a good next step in 24 of 24 with structured refusals and 8 of 24 with bare errors (0 of 8 on the two budget cases). Small sample, questionnaire rather than a real tool loop, scoring rules written by the agent. Treated as supported, not confirmed **[decided]**; a proper LLM eval comes later. |
| A4 | Models can wait if we give an appropriate `retry_after` | **Partly confirmed by spike (2026-12-14).** Four model subagents (2 Haiku, 2 Sonnet) were each given a real call on the live service that drew a 9 to 27 s promise, with no instruction to wait. All four waited the quoted time and were admitted. Only 2 of 4 got in on the first return: the other two waited through a background command, came back about 6 s late, and missed the 5 s promise window. So models do wait, but not precisely. Mitigation: a wait tool, validated but deferred **[decided]** (see Later). Rerun with a throwaway wait endpoint, same prompt, nothing said about the tool: all 4 found it in the refusal's next step, used it, and were admitted on the first return, 0 to 1.8 s after the slot opened (server log), inside the 5 s window. Four runs, one harness. |
| A5 | One instance is enough for the demo | **Untested** until deployed. Render's free tier sleeps when idle: the first request after that is slow and state is reset (accepted). |
| A6 | We can give a reasonable up-front guesstimate of what a request will consume (for example from `EXPLAIN`: full table scan or not, size of the result) | **Assumed.** `cost` on every call is that guesstimate. The simulated backend draws actual consumption around it, with a visible error parameter. |
| A7 | Service requests are cancellable | **Assumed.** Used to stop a call that reaches its hold, and to release everything when a client disconnects. |

## How it works

**Cost units.** Every call declares `cost`, an integer guesstimate in abstract units (think rows
scanned).

**Tasks.** `POST /v1/tasks {budget}` creates a task. Subagents are just `agent_id` strings that
call under the same `task_id`. The ledger keeps `budget`, `spent`, `held`, and spend per agent.

**Calls.** `POST /v1/tasks/{id}/calls {agent_id, cost}` is the single admission point. Admitted
calls run on the simulated backend and are settled before the response returns:

1. Budget, strict **[decided]**: admit only if `spent + held + cost <= budget`; then
   `held += cost`.
2. Capacity: the controller's current **limit** (units/s) is split into two lanes (below). If
   the immediate lane has `cost` tokens, the call runs now. Otherwise the caller gets the next
   slot in the promise lane, and the response is a refusal with a promise.
3. Run and settle: the backend reports what the call consumed. That amount moves from `held` to
   `spent`; the rest of the hold is refunded to the budget.
4. Guesstimate too low **[decided]**: a call that reaches its hold before finishing is cancelled
   (A7), charged its hold, and answered with `estimate_exceeded`. A wrong guesstimate therefore
   costs that one call; it cannot push the task over budget or take capacity promised to others.

**Two lanes** **[decided: review fix, approved]**. The limit is never handed out twice:

- Promise lane: slots are laid end to end on a timeline, each `cost / (0.7 * limit)` long, using
  the limit at the moment the promise is made. A promise's `retry_after` is the end of its slot.
- Immediate lane: a small token bucket (`burst_units`, default 5) that refills with whatever
  the promise lane is not using at that moment: the full limit when no slot is running, the
  limit minus the lane's rate while one is. So while a queue exists, about 70 % of the limit
  serves the queue in order and about 30 % serves whoever arrives when a token is free.

Admissions in any interval are therefore at most `burst + limit * T`, plus promises redeemed
late inside their window (`promise_window_s`, default 15 s **[decided]**, raised from 5 s
after the A4 spike). After a cut to 0.7 x, slots quoted
before the cut use the whole new limit, the immediate lane gets nothing until they drain, and
no promise moves. (The earlier draft used one bucket that could go negative. Its debt was
repaid at the full limit while the promises were redeemed at 0.7 of it, so new arrivals were
admitted on top of the returning queue: up to 1.7 x the limit, which breaks S2 a.)

**`kind` and `retry_after_kind`** **[decided]**. Two separate fields. `kind` says why the call
was refused. `retry_after_kind` says what the `retry_after_s` next to it is worth:

| `retry_after_kind` | Meaning |
|---|---|
| `promise` | A slot and the budget are reserved. Come back inside the window and you are admitted. |
| `hint` | A best estimate that cannot be guaranteed. `message` says what it is based on. |
| `none` | Waiting will not help; `retry_after_s` is null. |

| `kind` (why refused) | `retry_after_kind` |
|---|---|
| `rate_limited`: capacity is committed to earlier callers | `promise` |
| `too_early`: you hold a promise and came back before its time | `promise` (the same one) |
| `capacity_reduced`: the limit was cut and your promised slot moved | `promise` (the new slot) |
| `overloaded`: the queue is longer than `max_wait_s`, nothing was reserved | `hint` |
| `backend_unavailable`: the backend is failing and traffic is blocked | `hint` (next health check) |
| `backend_failed`: this one call failed on the backend | `hint` |
| `estimate_exceeded`: the call was stopped at its estimate | `hint` |
| `budget_exhausted`: the task's budget cannot cover this cost | `none` |
| `cost_too_large`: larger than any single call may be | `none` |
| `task_closed`: the task was cancelled | `none` |

**Promises.** A promise holds both capacity and budget. It is keyed by `(task_id, agent_id)`, so
a client that just waits and resends the same request redeems it; no token needs to be echoed.

- Back inside the window: admitted, whatever other traffic is doing (I3).
- Back early: `too_early`, the same promise, the remaining wait. No penalty, no second promise.
- Back late: handled as a new request; the response says `lost_promise: expired` and, in
  `numbers`, by how much (`late_by_s`).
- Asking for a larger cost than promised forfeits the promise: `lost_promise: forfeited`.
- Promise times are quoted against 0.7 x the current limit, so one cut by the feedback loop
  (below) never breaks a promise that was already made.

**When a promise cannot be kept** **[decided: new `retry_after` plus a reason]**. The client
learns it on its next contact, early or on time, and `kind` is:

- `capacity_reduced`: the limit was cut further than the headroom covers. Promises are replayed
  oldest first against the new limit. One that is still ready on time is untouched. One that is
  not keeps its place in line and gets a later time, which is again a `promise`. If the new time
  would be past `max_wait_s`, the kind is `overloaded`, the retry is a `hint`, and
  `lost_promise` is `revoked`.
- `backend_unavailable`: traffic is blocked. Every outstanding promise is revoked and its budget
  hold released; the retry is a `hint` pointing at the next health check; `lost_promise` is
  `revoked`.
- `task_closed`: the task was cancelled; nothing to retry; `lost_promise` is `revoked`.

Every refusal counts how many times this caller has been rescheduled, and `next_steps` changes
when the count grows (shrink the request, or report upward), so a flapping backend does not
produce an endless polite loop.

**Refusal body** **[decided: flat]** (one schema for every kind):

```json
{
  "admitted": false,
  "kind": "rate_limited",
  "message": "Your earlier reservation expired 0.9 s before you returned. 500 units are queued ahead of you; your slot opens in 12.70 s. A slot and the budget for this call are reserved for you.",
  "numbers": {"cost": 500, "limit_units_per_s": 80, "available_now_units": 0, "queued_units_ahead": 500, "late_by_s": 0.9},
  "retry_after_s": 12.7,
  "retry_after_kind": "promise",
  "retry_before_s": 27.7,
  "lost_promise": "expired",
  "next_steps": [
    {"action": "wait_then_retry", "detail": "Wait retry_after_s, then resend the same request; it will be admitted."}
  ]
}
```

| Field | Present | Meaning |
|---|---|---|
| `admitted` | always | `false` on a refusal |
| `kind` | always | Why this call was refused |
| `message` | always | One or two plain sentences, including what happened to a lost promise |
| `numbers` | always | The figures behind the decision; keys vary by kind |
| `retry_after_s` | always, may be null | Seconds to wait; null when waiting will not help |
| `retry_after_kind` | always | `promise`, `hint` or `none` |
| `next_steps` | always | One or more `{action, detail}` |
| `retry_before_s` | only with a promise | The deadline: come back before this many seconds have passed |
| `lost_promise` | only when a promise the caller held no longer stands | `expired` (came back after the window), `forfeited` (asked for more than promised) or `revoked` (withdrawn by the server; `kind` says why). Reported once. |

Optional fields are omitted, not null. A promise is found by task and agent, so it has no id.
`queued_units_ahead: 0` means nobody is ahead: the wait is only the time this call's own slot
takes to build up, and the message says that instead of blaming earlier callers.

HTTP status: 429 for `rate_limited`, `too_early`, `capacity_reduced`, `overloaded` (with a
`Retry-After` header only when the retry is a `promise`); 503 `backend_unavailable`; 502
`backend_failed`; 409 `budget_exhausted`, `estimate_exceeded`, `task_closed`; 413
`cost_too_large`.

**`max_wait_s`** **[decided: 30 s]**. The longest wait a promise may quote. For N callers of
cost c arriving at once, the last one is quoted `N * c / (0.7 * limit)`. The demo backend is
sized at 100 units/s with a typical call costing 1 unit, so for the 1000-agent herd:

| Limit when the herd arrives | Limit (units/s) | Last agent's wait |
|---|---|---|
| At the backend's true capacity | 100 | 14.3 s |
| At the loop's peak (about 90 % of capacity) | 90 | 15.9 s |
| At the loop's average (about 76 %) | 76 | 18.8 s |
| Just after one cut (about 63 %) | 63 | 22.7 s |
| After two cuts (about 44 %) | 44 | 32.5 s |

30 s covers every state short of a double cut. (A 20 s cap would pass S2 only when the herd
lands in the upper half of the loop's cycle.)

**Finding the limit** **[decided: no out-of-band capacity signal; minimal loop]**. The
controller is never told the backend's capacity. Once per evaluation window (1 s) it looks at
the latency of the backend calls it made:

- p99 above `target_p99_ms`: `limit = limit * 0.7`.
- otherwise: `limit = limit + 1`.

Three additions to the owner's rule, each because the bare rule misbehaves without it
**[decided: accepted]**:

- The limit only grows in a window where more than half of it was used. Otherwise it climbs
  without bound while the system is idle and the next burst overloads the backend.
- After a cut, the next window is skipped. Calls admitted before the cut are still finishing
  and would trigger a second cut for the same cause.
- A window with too few calls to estimate a p99 changes nothing.

The limit has a floor (`min_limit`) and a starting value (`initial_limit`); both are visible
parameters. Because the limit only grows under load, a controller that has been idle since
start is still at `initial_limit`; the scenarios therefore warm up under steady traffic first.

"Add 1" is in units/s, so cost units are kept coarse: 1 unit is a typical call. The default
`target_p99_ms` is 10x the unloaded latency, which the backend model reaches at about 90 %
utilization. The limit then cycles between about 63 % and 90 % of capacity, averaging about
76 %, which is the margin over S3's 65 %.

**Outage** **[decided]**. If at least half the backend calls in the last 10 s failed or timed
out (and there were enough calls to judge), the controller blocks all traffic: kind
`backend_unavailable`. While blocked it lets one call through per check interval as the health
check; the first one that succeeds reopens traffic, and one that fails gets
`backend_unavailable` like everyone else. The limit keeps its value across the outage.

**Time.** The core is synchronous and takes `now` as an argument; it never reads a clock and
starts no tasks. The live service passes `clock.monotonic()`; expiry, the feedback loop and the
outage check are evaluated lazily at the start of each operation. The scenario engine drives
the same core from a discrete-event loop with a seeded `random.Random`, so simulated time needs
no fake clock in `src/`. Spike: a 60 s ramp to 3x load (about 10,500 arrivals) took 11.2 s on
`FakeClock` with one asyncio task per client and 0.03 s on a plain event loop, so **[decided]** every scenario and every 200-seed test runs
on the heap-based event loop, never on `FakeClock`. `FakeClock` is kept for the small ASGI
concurrency tests in slices 1 and 2, which cover real asyncio interleavings in the FastAPI layer.

**Simulated backend** **[decided: model accepted]**. Visible, editable parameters:

- `capacity_units_per_s` (default 100): what the backend can really do. The controller cannot
  read it.
- `base_latency_ms`, `latency_ms_per_unit`: an unloaded call's duration.
- Load: utilization is the units started in the trailing 1 s over `capacity_units_per_s`.
  Below 100 %, latency is multiplied by `1 / (1 - utilization)`, up to `max_latency_ms`; a call
  that reaches that cap times out. At or above 100 % the formula is not used **[decided]**:
  the call goes straight to the cap and times out.
- `estimate_error`: actual consumption is drawn around `cost` within this fraction (A6).
- `error_rate`, and an `outage` switch.

One pure function draws a call's duration, consumption and outcome from an injected RNG and the
backend's current utilization; the live service sleeps for it through `Clock`, the scenario
engine schedules it as an event.

**Scenarios** (simulated time, from a seed), one per criterion:

- `fanout` (S1): 50 subagents against one 1000-unit budget at the same instant.
- `herd` (S2): after a warm-up under steady traffic, 1000 agents at the same instant; they wait
  as told. Run again against a baseline
  limiter (plain token bucket, bare 429 with a `Retry-After` hint) for comparison.
- `overload` (S3): arrivals climb over 10 s to 3x backend capacity and hold; clients wait as
  told **[decided]**; measured from 15 s. `blind_pct` is a knob that makes a share of clients
  ignore refusals. Run again with nothing in front of the backend for comparison.
- `brownout` (S4a): arrivals hold at 1.5x capacity; at 15 s the backend drops to 40 units/s.
  A moved slot is requoted at the full new limit, so it has no headroom against a further cut.
- `outage` (S4b): the backend fails, then recovers.

Each run returns a timeline, summary numbers, and the criteria and invariant checks with pass
or fail.

**Public exposure** **[decided: open, no auth]**. State is bounded: caps on tasks, promises,
agents per scenario and simulated duration; idle tasks are evicted. Any visitor can change the
simulated backend's parameters or reset the demo.

## System invariants

| | Invariant | Test |
|---|---|---|
| I1 | For every task at every instant, `spent + held <= budget`. | Seeded random interleavings of calls, settles and expiries from many agents; concurrent requests through the ASGI app with calls held in flight (a check-then-act implementation fails it). |
| I2 | Conservation: a call is charged at most its hold, and each hold is released exactly once (settle, refund, expiry, revocation or cancellation), so `held` returns to 0 when nothing is in flight or promised. | Ledger sum checked after every step of the interleaving test; fault injection: backend hang, timeout, client disconnect. |
| I3 | A request that redeems a live promise inside its window is admitted. | Unit tests; scenario checker with adversarial competing traffic. |
| I4 | A client whose promise was moved, dropped or expired is told so on its next contact, through `kind` (`capacity_reduced`) or `lost_promise`; promises change only for `capacity_reduced`, `backend_unavailable`, `task_closed` or expiry. | Unit tests per reason; scenario checker counts silent refusals, must be 0. |
| I5 | Only `retry_after_kind: promise` is backed by a reservation, and it always is; a single cut of the limit breaks no existing promise; with promises redeemed on time, admissions in any interval T are at most `burst + limit * T`. | Unit tests; property test over random limits, arrivals and promise queues. |
| I6 | Every refusal has `kind`, `message`, `numbers`, `retry_after_kind`, `next_steps`; `retry_after_s` is null exactly when `retry_after_kind` is `none`, and `retry_before_s` is present exactly when it is `promise`. | Schema test over every refusal produced in unit tests and scenarios. |
| I7 | A scenario is a pure function of (name, seed, parameters). | Run twice, compare; lint already bans wall-clock reads. |
| I8 | State is bounded: exceeding a cap is an explicit refusal, never unbounded growth. | Unit tests at each cap. |

## Vertical slices

### Slice 1: a thin admission decision on the public host (tests A1)

- Scope: `POST /v1/tasks`, `GET /v1/tasks/{id}`, `POST /v1/tasks/{id}/calls` with the strict
  budget rule only (instant backend, no capacity limit yet), the refusal schema with
  `budget_exhausted`, `/docs`, `/healthz`, Dockerfile, Render deploy.
- Acceptance: the public URL serves `/docs` and refuses an over-budget call with a valid
  refusal, inside 90 minutes of starting slice 1; 50 concurrent subagents cannot pass the budget.
- Tests: ledger unit tests; I1 and I2 interleaving test; schema test (I6).

### Slice 2: promises

- Scope: the two capacity lanes at a fixed limit, promises (issue, redeem, early, late, forfeit),
  `retry_after_kind`, `overloaded`, `cost_too_large`.
- Acceptance: a client that waits `retry_after_s` and resends is admitted while other traffic
  keeps arriving.
- Tests: unit tests per kind; I3 through the ASGI app with `FakeClock`; I5 property test.

### Slice 3: simulated backend and scenarios (S1, S2)

- Scope: the backend model, cancel at the hold, discrete-event engine, checker, `fanout` and
  `herd` with the baseline limiter, `POST /v1/scenarios/{name}/run {seed, params}`.
- Acceptance: S1 and S2 pass over 200 seeds at a fixed limit; same seed, identical output.
- Tests: determinism (I7); fault injection for hang, timeout, disconnect and backend error;
  one test that a deliberately broken core makes the checker fail.

Order **[decided 2026-12-14]**: 5A, 4A, 4B, 4D, 4C, 5B (caps before outage: the service is public and unbounded until they exist). Slices 4 and 5 are each
split so that something a reviewer can open exists early and the outage work comes last.

### Slice 5A: thin dashboard

- Scope: one static page at `/`, no build step: a scenario runner with the criteria table, the
  comparison with the plain limiter, per-second charts and sample refusals. The try-it panel
  for the live service was built, then removed **[decided 2026-12-14: out of scope]**: next to
  the scenarios it confused more than it showed. The live API is still reachable from `/docs`.
- Acceptance: a reviewer can see S1, S2 and S5 demonstrated without leaving the browser.
- Tests: the page responds; manual browser check of the deployed URL.

### Slice 4A: feedback loop and overload (S3)

- Scope: the feedback loop, a limit the gate can change, the `overload` scenario, and the main
  degradation chart on the dashboard. No rescheduling yet: until 4B, promises made before a
  second cut keep their times.
- Acceptance: S3 passes over 200 seeds; S2 still passes with the loop running.
- Tests: loop unit tests; the limit change in the gate and in the live service.

### Slice 4B: brownout (S4a)

- Scope: rescheduling on a cut (`capacity_reduced`) and the `brownout` scenario.
- Acceptance: S4 (a) passes over 200 seeds.
- Tests: rescheduling unit tests; I4 tests.

### Scenario review **[decided 2026-12-14]**

- Brownout reports recovery: the seconds until timeouts stop after the drop, the work completed
  from then on, and any timeouts later. These are reported numbers, not a criterion.
- Outage runs at 1.5x capacity so a queue of promises is waiting when traffic is blocked.
- Overload keeps the full `blind_pct` slider; its description says why 65 % is the target and
  that repeat no-shows would be downgraded to a hint (not built).
- Herd `cost` is limited to 1 to 2.

### Slice 4C: outage (S4b)

- Scope: the outage block and health check, and the `outage` scenario. Built as decided, with
  these details: a window needs at least 10 calls to be judged; the health check is one real
  call every 2 s; only failed calls count, not timeouts, which are overload and belong to the
  feedback loop (so an outage that shows only as timeouts is not detected by the block); the
  call whose failure trips the block is itself answered `backend_unavailable`; a health check
  whose client disconnects hands its turn to the next caller.
- Acceptance: S4 (b) passes over 200 seeds.
- Tests: outage open and reopen.

### Slice 4D: caps (I8)

- Scope **[decided 2026-12-14]**: 1000 tasks, and creating one more evicts the oldest task
  that has nothing reserved (503 if every task has); 1000 agents per task, refusing only
  agents new to the task (`too_many_agents`, 409); lost-promise notes capped, oldest evicted on
  insert; 500 backend calls in flight, counted without blocking and refused at once
  (`too_many_in_flight`, 429, a hint); 2 scenario runs at once (429). Scenarios model each
  client as an agent, so they run with their own agent cap above the event cap.
- When the in-flight cap trips, a caller returning on a promise is refused too, with a hint;
  its promise is untouched and stays redeemable inside its window. This is the one case where
  I3 gives way, and the cap is sized as a backstop far above what the rate limit admits.
- Not built: `DELETE /v1/tasks/{id}`.
- Tests: I8 tests at each cap.

### Slice 5B: live controls — out of scope **[decided 2026-12-14]**

Not built. Trying the live service from the dashboard is out of scope for the prototype: the
dashboard shows scenarios only, and S1 to S4 are demonstrated there in simulated time. What
follows is the scope as it was planned.

- Scope: `GET/PUT /v1/backend` and, on the dashboard, live state (limit, bucket level,
  promises, task ledgers per agent) and backend controls. Final deploy.
- Acceptance: a reviewer can see S1 to S5 demonstrated without leaving the browser.
- Tests: the state endpoint responds; manual browser check of the deployed URL.

## Later

- Service storage going down gracefully (S4 c): fail closed, that is, refuse with a structured
  reason whenever a hold cannot be recorded. Comes back with durable storage; the owner will
  expand on it.
- Let the last call straddle the budget, so no remainder is stranded: when stranded remainders
  show up in `fanout` or the owner asks.
- Give repeat no-show agents a hint instead of a promise. An agent that was promised a slot
  and never came back wasted that slot's share of the limit; after it has done so more than
  once, answer it with `retry_after_kind: hint` and reserve nothing until it redeems one.
- Top up a running call instead of cancelling it at its hold: when `estimate_exceeded` wastes
  a visible share of work in the scenarios.
- Wait tool **[decided: deferred, not in slice 3]**. A separate endpoint,
  `GET /v1/tasks/{id}/wait?agent_id=...`, that holds the request open until the caller's slot
  opens and then answers `ready`; refusals with a promise would name it in `next_steps`.
  Validated by spike: without it 2 of 4 agents were admitted on their first return, with it 4
  of 4. Optional for clients, bounded by `max_wait_s`, cancellable; if a slot moves during the
  wait, the wait runs to the new time. Comes back when the owner schedules it.
- Waiting inside the call itself (the call is held open and then runs, with no refusal at all):
  if agents still miss windows with the wait tool.
- Fairness between tasks (per-task share of the promise queue): when a scenario shows one
  fanned-out task pushing another task's waits to `max_wait_s`.
- Sub-budgets per subagent or a task tree: when a subagent starves its siblings in `fanout`.
- A real MCP server in front of a real database: when A2 and A6 are tested for real.
- An LLM eval of model behavior on refusals (A3, A4), with a real tool loop and independent
  trials: the owner will schedule it; the spike only supports A3.

## Open questions / risks

- **S3 margin.** The loop's average is about 76 % of capacity on paper against a bar of 65 %.
  Skipped windows after a cut and noise in p99 eat into that; the `overload` scenario gives the
  real number.
- **S2 (b) against the loop.** Quoting promises at 0.7 x the limit **[decided]** protects them
  from one cut, at the price of quoting waits about 40 % longer than needed. Two cuts close
  together, which is what a real brownout looks like, still move promises, with a reason.
- **Queue jumping under overload.** With two lanes, about 30 % of the limit goes to callers who
  happen to arrive when a token is free, ahead of callers already waiting on a promise. Giving
  that share to the queue instead would cap throughput at 0.7 x the limit, about 53 % of
  capacity, and fail S3.
- **Cold start.** A herd that arrives before the loop has warmed up is quoted against
  `initial_limit` and may not fit inside `max_wait_s`. S2 is measured after warm-up.
- **Late redemptions.** Promises redeemed late in their window arrive on top of the current
  slots, so the backend can briefly see more than the limit. The 15 s window makes this larger
  than at 5 s, and a no-show holds its budget 10 s longer; `herd` and `overload` measure it.
- **No-show promises waste capacity** (found in 4A). A client that ignores its refusal still
  holds a slot, and nothing gives that share of the limit back; the loop regains it only at
  1 unit/s. In `overload` at 3x capacity, units completed within 1 s were 70 to 74 % of
  capacity with clients that wait, 63 to 66 % with 20 % blind clients and 59 to 74 % with
  50 %, so S3 is claimed for waiting clients only. Modelling blind clients as
  exponential-backoff retriers was worse (48 to 56 %, with backend timeouts) because their
  late returns bunch up. The promise window made no difference (5 s and 15 s were identical).
  Not built: returning an expired slot's units to the immediate lane (it would change I5),
  and the hint-for-repeat-no-shows idea in Later.
- **Promise window against imprecise waiters.** In the A4 spike, half the agents returned later
  than the 5 s window because their own tooling added delay, lost the promise and queued
  again. The window is now 15 s, which would have covered every miss in that spike (the
  latest was about 6 s late). The wait tool, which removes the problem, is deferred.
- **Scope against the 5-hour box** **[decided]**. Five slices, the last two heavy. The main
  degradation and overload chart is never cut. If time runs short, cut in this order: outage
  (the block, the health check and its scenario), live backend controls, baseline limiter.
- A1 to A5 are untested; A3 cannot be settled inside this prototype.
- A public service without accounts can be reset or reconfigured by any visitor.
- Render's free tier sleeps when idle; a reviewer's first request is slow and state is reset.
