Stage: prototype

Status: synced to the shipped code on 2026-12-14. Lines marked **[decided]** record the owner's
answers. This file holds the design and its architectural decisions; what was built slice by
slice, how it was built and verified, and the known gaps are in `HANDOFF.md`.

# Tollbooth: agent-aware admission control

**Goal.** An admission controller in front of a (simulated) database that agents can reason
about: budgets are scoped to a task and shared by its subagents, a `retry_after` says what kind
of commitment it is, and every refusal carries a kind, numbers and next steps.
**Success.** 50 subagents cannot overspend a shared budget; 1000 agents told when to come back
are all let in on the first try without overloading the backend; at 3x load the backend still
does useful work at 65 % of its capacity; brownouts and outages never break a promise silently.
All of it is checkable from a browser at a public URL.
**Slice 1 proved** that a hosted URL is live inside the first 90 minutes, serving a real (thin)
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
| S4 | Handles: (a) backend brownout: never silently break a promise; may cut the traffic limit. (b) backend outage: if half the calls fail over 10 s, block traffic; reopen at the first successful check. (c) service storage going down gracefully. | `brownout`: silent refusals of waiting clients = 0, and the limit ends below the new capacity; the time for timeouts to stop and the work completed afterwards are reported, not judged. `outage`: traffic is blocked within 10 s of the backend starting to fail, and resumes within one check interval of its recovery. (c) is deferred to Later; the policy when it comes is fail closed **[decided]**. |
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
| A5 | One instance is enough for the demo | **Held for the demo (2026-12-14).** One free Render instance served every scenario run and check made during the build; the largest scenario took under 3 s there. Not load-tested. The free tier sleeps when idle: the first request after that is slow and state is reset (accepted). |
| A6 | We can give a reasonable up-front guesstimate of what a request will consume (for example from `EXPLAIN`: full table scan or not, size of the result) | **Assumed.** `cost` on every call is that guesstimate. The simulated backend draws actual consumption around it, with a visible error parameter. |
| A7 | Service requests are cancellable | **Partly built.** A call that reaches its hold is stopped there by the simulated backend. Cancelling the task that runs a call refunds its hold in full (tested). A real HTTP client disconnect does not cancel the handler, so that call completes and is charged. |

### Spikes

Throwaway code in `spike/` (git-ignored). What each one changed in the design:

| Spike | Result | Design consequence |
|---|---|---|
| Hosting (A1) | A container was live on Render's free tier 38 s after the service was created. | Render free tier, one instance, Docker. |
| Refusals (A3) | A good next step in 24 of 24 situations with structured refusals, 8 of 24 with bare errors. Small sample, questionnaire, scored by the agent. | The flat refusal body with `kind`, `numbers` and `next_steps`. A3 stays "supported, not confirmed". |
| Waiting (A4) | 4 of 4 model subagents waited the quoted time; 2 of 4 came back about 6 s late and missed a 5 s window. | `promise_window_s` raised from 5 s to 15 s. |
| Wait endpoint (A4) | With an endpoint that holds the request until the slot opens, 4 of 4 were admitted on the first return. | Validated and deferred: see Later. |
| Ramp on `FakeClock` | 60 s of 3x load took 11.2 s with one asyncio task per client, 0.03 s on a plain event loop. | Scenarios run on a heap-based event loop, never on `FakeClock`. |

## How it works

**Architecture.** One process. The admission core is synchronous and takes `now` as an
argument; two drivers call it: the live service on real time, and the scenario engine on
simulated time. Each scenario run builds its own copy of the core and shares nothing with the
live service.

```mermaid
flowchart TB
    agents["Agents: subagents of a task"]
    reviewer["Reviewer's browser"]

    subgraph process["One process on Render: state in memory"]
        api["api.py: FastAPI, request and response models, HTTP status per kind"]
        dash["dashboard.html: scenario tabs, charts"]

        subgraph live["Live path, real time through Clock"]
            svc["service.py: Admission.call, the only async path"]
            sim["backend.py: SimulatedBackend, sleeps on the clock"]
        end

        subgraph core["Admission core: synchronous, takes now, never reads a clock"]
            ledger["ledger.py: budgets, holds, caps, eviction"]
            gate["gate.py: two lanes, promises"]
            loop["controller.py: feedback loop, sets the limit"]
            breaker["outage.py: outage block, health check"]
            refusals["refusals.py: kinds, one refusal schema"]
        end

        subgraph simulated["Scenario path, simulated time from a seed"]
            scen["scenarios.py: event loop, five scenarios, checks"]
        end

        model["backend.py: BackendModel, latency = unloaded / (1 - utilization)"]
    end

    agents -->|"POST /v1/tasks, POST /v1/tasks/{id}/calls"| api
    reviewer -->|"GET /, /docs"| api
    reviewer -->|"POST /v1/scenarios/{name}/run"| api
    api --> dash
    api --> svc
    api -->|"worker thread, at most 2 runs"| scen
    svc --> ledger
    svc --> gate
    svc --> loop
    svc --> breaker
    svc -->|"run(cost), 5 s timeout"| sim
    sim --> model
    scen -->|"its own core per run"| core
    scen --> model
    gate --> ledger
    gate --> refusals
    loop -.->|"new limit"| gate
    breaker -.->|"revoke all promises"| gate
```

Solid arrows are calls. Dotted arrows are effects the service (or the scenario engine) carries
from one core part to another: the loop's new limit is handed to the gate, and when the outage
block trips, the gate is told to revoke every promise.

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
4. Guesstimate too low **[decided]**: a call that reaches its hold before finishing is stopped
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
| `too_many_agents`: the task has its maximum number of agents and this one is new | `none` |
| `too_many_in_flight`: the service is running its maximum number of backend calls | `hint` |

`task_closed` was designed and not built: there is no endpoint that closes a task.

**Promises.** A promise holds both capacity and budget. It is keyed by `(task_id, agent_id)`, so
a client that just waits and resends the same request redeems it; no token needs to be echoed.

- Back inside the window: admitted, whatever other traffic is doing (I3).
- Back early: `too_early`, the same promise, the remaining wait. No penalty, no second promise.
- Back late: handled as a new request; the response says `lost_promise: expired` and, in
  `numbers`, by how much (`late_by_s`).
- Asking for a larger cost than promised forfeits the promise: `lost_promise: forfeited`.
- Promise times are quoted against 0.7 x the current limit, so one cut by the feedback loop
  (below) never breaks a promise that was already made.

**Life of a request and its promise.** One machine per `(task_id, agent_id)`. Budget is held
from the moment a call is admitted or promised until it is settled, expired, forfeited or
revoked; every exit releases the hold exactly once (I2).

```mermaid
stateDiagram-v2
    [*] --> Deciding: POST calls

    Deciding --> Refused: budget_exhausted, cost_too_large, too_many_agents, overloaded, too_many_in_flight, backend_unavailable
    Deciding --> Running: a token is free in the immediate lane, budget held
    Deciding --> Promised: rate_limited, a slot and the budget are held

    Promised --> Promised: back early, too_early, same promise
    Promised --> Moved: the limit is cut and the slot is no longer on time
    Moved --> Promised: next contact is told capacity_reduced, with the new time
    Promised --> Running: back inside the window, redeemed
    Moved --> Running: back inside the new window, redeemed
    Promised --> Lost: window closed, expired
    Promised --> Lost: asked for more than promised, forfeited
    Promised --> Lost: cut pushes the slot past max_wait_s, revoked
    Promised --> Lost: outage block trips, revoked
    Moved --> Lost: expired or revoked the same way

    Lost --> Deciding: next contact is a new request and is told lost_promise, once

    Running --> Settled: finished, charged what it consumed
    Running --> Settled: reached its hold, estimate_exceeded, charged the hold
    Running --> Settled: failed or timed out, backend_failed, charged nothing
    Running --> Settled: cancelled, charged nothing

    Refused --> [*]
    Settled --> [*]
```

`Lost` holds nothing: the budget hold and the slot are released when the promise is lost, and
only a note remains so the owner can be told. `Moved` is a promise like any other, flagged
until its owner has heard about the new time. The outage block has its own two states, open
and blocked, described under Outage below.

**When a promise cannot be kept** **[decided: new `retry_after` plus a reason]**. The client
learns it on its next contact, early or on time, and `kind` is:

- `capacity_reduced`: the limit was cut further than the headroom covers. Promises are replayed
  oldest first against the new limit. One that is still ready on time is untouched. One that is
  not keeps its place in line and gets a later time, which is again a `promise`. If the new time
  would be past `max_wait_s`, the promise is withdrawn and its hold released; the caller's next
  request is handled as a new one and its answer carries `lost_promise: revoked`.
- `backend_unavailable`: traffic is blocked. Every outstanding promise is revoked and its budget
  hold released; the retry is a `hint` pointing at the next health check; `lost_promise` is
  `revoked`.

A `capacity_reduced` refusal counts how many times this caller's slot has been moved
(`times_rescheduled` in `numbers`), and `next_steps` changes when the count passes one (shrink
the request, or report upward), so a flapping backend does not produce an endless polite loop.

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

HTTP status: 429 for `rate_limited`, `too_early`, `capacity_reduced`, `overloaded`,
`too_many_in_flight` (with a `Retry-After` header only when the retry is a `promise`); 503
`backend_unavailable`; 502 `backend_failed`; 409 `budget_exhausted`, `estimate_exceeded`,
`too_many_agents`; 413 `cost_too_large`. Outside the refusal schema: 404 for an unknown task,
503 when a task cannot be created because every task has budget reserved, 429 when two scenario
runs are already under way.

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
lands in the upper half of the loop's cycle.) As shipped the limit starts at 80 units/s and
`herd` runs from that start, so the last of 1000 agents is quoted 17.9 s.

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
- A window with too few calls to estimate a p99 (fewer than 10) changes nothing.

Two more, found in review **[decided 2026-12-14]**:

- A failed call is not a latency sample. A backend that fails fast would otherwise look healthy
  and push the limit up. Timeouts are the overload signal and do count.
- In the live service the loop has no task of its own: a window is closed by the first call
  that arrives after it has run its length.

The limit has a floor (5 units/s) and a starting value (80 units/s) and no ceiling. Because it
only grows under load, a controller that has been idle since start is still at 80; `overload`
is measured after a 15 s warm-up.

"Add 1" is in units/s, so cost units are kept coarse: 1 unit is a typical call. The default
`target_p99_ms` is 10x the unloaded latency, which the backend model reaches at about 90 %
utilization. On paper the limit cycles between about 63 % and 90 % of capacity, averaging about
76 %. Measured in `overload` over 60 seeds it moved between 56 and 88 units/s, and 68 to 75 %
of capacity completed within 1 s, against S3's 65 %.

**Outage** **[decided]**. If at least half the backend calls in the last 10 s failed (and
there were at least 10 calls to judge), the controller blocks all traffic: kind
`backend_unavailable`, with every promise revoked. While blocked it lets one real call through
every 2 s as the health check; the first one that succeeds reopens traffic, and one that fails
gets `backend_unavailable` like everyone else. The limit keeps its value across the outage.
Details fixed while building and in review **[decided 2026-12-14]**:

- Timeouts do not count as failures. They are overload and belong to the feedback loop, so an
  outage that shows only as timeouts is not detected by the block. A health check that times
  out does not reopen traffic either.
- The call whose failure trips the block is itself answered `backend_unavailable`.
- A health check whose client goes away, or that is refused before reaching the backend, hands
  its turn to the next caller. A call for an unknown task never uses one up.
- A failed health check is a real call: its hold is refunded in full.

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

- `fanout` (S1): 50 subagents against one 1000-unit budget at the same instant, with an
  estimate error of 0.3.
- `herd` (S2): 1000 agents at the same instant, at the starting limit; they wait as told, up to
  0.5 s late. Run again against a baseline limiter (plain token bucket, bare 429 with a
  `Retry-After` hint) for comparison. `cost` is limited to 1 to 2 **[decided]**.
- `overload` (S3): arrivals climb over 10 s to 3x backend capacity and hold; clients wait as
  told **[decided]**; measured from 15 s. `blind_pct` is a knob that makes a share of clients
  ignore refusals. Run again with nothing in front of the backend for comparison.
- `brownout` (S4a): arrivals hold at 1.5x capacity; at 15 s the backend drops to 40 units/s.
  A moved slot is requoted at the full new limit, so it has no headroom against a further cut.
  Reports how long timeouts take to stop and the work completed afterwards.
- `outage` (S4b): arrivals hold at 1.5x capacity, so a queue of promises is waiting; at 15 s
  the backend fails every call for 10 s, then recovers.

Each run returns a timeline, summary numbers, and the criteria and invariant checks with pass
or fail. "Completed" work counts only calls that finished within 1 s: a call that failed, timed
out or was stopped at its estimate is not counted. A run is cut off at 60,000 events and says
so.

**Public exposure** **[decided: open, no auth]**. State is bounded (I8) **[decided]**:

- 1000 tasks; creating one more evicts the oldest task with nothing reserved, and is refused
  with a 503 if every task has.
- 1000 agents per task; only an agent new to the task is refused (`too_many_agents`).
- 100,000 agent ids across all tasks **[decided 2026-12-14]**. One more evicts the oldest task
  with nothing reserved, never the caller's own, and that task's ids go with it. If no task can
  be evicted, the new agent is refused (`too_many_agents`); known agents are still served.
- 500 backend calls in flight, counted without blocking and refused at once
  (`too_many_in_flight`) before anything is reserved. A caller returning on a promise is
  refused too, with a hint; its promise is untouched. This is the one case where I3 gives way,
  and the cap sits far above what the rate limit admits.
- 10,000 lost-promise notes, oldest evicted on insert, each kept for 5 minutes.
- 2 scenario runs at once; scenario sizes are capped and a run stops at 60,000 events.

Scenarios model each client as an agent, so they run with their own agent cap (100,000), above
the event cap. No visitor can change the live backend's parameters: live controls were not
built.

**The dashboard** shows scenarios only: tabs per scenario, key numbers, the criteria table,
per-second charts, and the refusals the agents received. Trying the live service from the page
is out of scope **[decided 2026-12-14]**; the live API is reachable from `/docs`.

## System invariants

| | Invariant | Test |
|---|---|---|
| I1 | For every task at every instant, `spent + held <= budget`. | Seeded random interleavings of reserves and settles from many agents; concurrent requests through the ASGI app with calls held in flight (a check-then-act implementation fails it). |
| I2 | Conservation: a call is charged at most its hold, and each hold is released exactly once (settle, refund, expiry, revocation or cancellation), so `held` returns to 0 when nothing is in flight or promised. | Ledger sum checked after every step of the interleaving test; fault injection: backend hang, timeout, failure, and cancellation of the task running the call. |
| I3 | A request that redeems a live promise inside its window is admitted, unless the in-flight cap is reached (then it is refused with a hint and keeps its promise). | Unit tests; the scenario checker in `herd` and `overload`; a test that a gate which breaks promises makes the checker fail. |
| I4 | A client whose promise was moved, dropped or expired is told so on its next contact, through `kind` (`capacity_reduced`) or `lost_promise`; promises change only for `capacity_reduced`, `backend_unavailable`, forfeit or expiry. | Unit tests per reason; scenario checker counts silent refusals, must be 0. |
| I5 | Only `retry_after_kind: promise` is backed by a reservation, and it always is; a single cut of the limit breaks no existing promise; with promises redeemed on time, admissions in any interval T are at most `burst + limit * T`. | Unit tests in the gate; a seeded test over 200 seeds of random arrivals and costs at 3x overload (`test_promises_are_kept_and_the_limit_is_never_handed_out_twice`), at one fixed limit; a cut is covered by single-case unit tests, not over random limits; `herd` checks utilization over 200 seeds. |
| I6 | Every refusal has `kind`, `message`, `numbers`, `retry_after_kind`, `next_steps`; `retry_after_s` is null exactly when `retry_after_kind` is `none`, and `retry_before_s` is present exactly when it is `promise`. | Enforced when a refusal is constructed, so one that breaks the rule cannot exist; the HTTP response model checks the shape. |
| I7 | A scenario is a pure function of (name, seed, parameters). | Run twice, compare; lint already bans wall-clock reads. |
| I8 | State is bounded: exceeding a cap is an explicit refusal, never unbounded growth. | Unit tests at each cap. |

## Vertical slices

Moved to `HANDOFF.md`, "What was built", with what each slice shipped and how it was checked.

## Architectural decisions

The decisions that shape the system, each explained where it is marked **[decided]** above.
Decisions about how the prototype was built (slice order, test tiers, deploys, scope cuts) are
in `HANDOFF.md`.

| Decision | Chosen | Instead of |
|---|---|---|
| Budget rule | Strict: `spent + held + cost <= budget`; the hold is a hard cap | Letting the last call straddle the budget |
| Estimate too low | Stop the call at its hold, charge the hold | Topping up a running call |
| Capacity | Two lanes: promises at 0.7 x the limit, the rest to a small immediate bucket | One bucket that can go negative (admitted up to 1.7 x the limit) |
| Promise identity | Keyed by `(task_id, agent_id)`; resend the same request | A token the client must echo |
| Promise window | 15 s after the slot opens | 5 s (half the spike's agents missed it) |
| Longest promised wait | 30 s; beyond it `overloaded` with a hint | 20 s (fails S2 in half the loop's cycle) |
| Refusal body | Flat, one schema; `kind` and `retry_after_kind` separate; optional fields omitted | Nested per-kind bodies |
| A broken promise | Moved with a new time and a reason, or withdrawn with `lost_promise` | Silent refusal |
| Finding the limit | Feedback on the latency of our own calls only | An out-of-band capacity signal |
| Loop samples | Timeouts count, failed calls do not | Every finished call |
| Outage | Block at half the calls failing over 10 s; one real call every 2 s as the check | A separate health endpoint |
| Timeouts and the outage block | Never count towards blocking, never reopen | Treating a timeout as a failure |
| Caps | Evict the oldest idle task, at the task cap and at the total agent cap; refuse only new agents; fail fast on in-flight | Blocking queues or refusing known agents |
| Time | Core is synchronous and takes `now`; live service injects `Clock` | Reading a clock in the core |
| Scenarios | The real core on a heap-based event loop, seeded | `FakeClock` with a task per client |
| Exposure | Public, no accounts, state in memory in one process | Auth, tenants, durable storage |
| No-show promises | Slot is not reclaimed; S3 claimed for clients that wait | Returning expired slots to the immediate lane (changes I5) |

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
- Live backend controls (`GET/PUT /v1/backend`) and live state on the dashboard: out of scope
  for the prototype **[decided 2026-12-14]**; comes back if reviewers need to see the outage
  block or the loop act on the live service rather than in a scenario.
- Closing or deleting a task (`task_closed`, `DELETE /v1/tasks/{id}`): when a parent agent needs
  to cancel a fan-out.
- Cancelling the call when its HTTP client disconnects (A7): before real traffic.
- A ceiling on the limit, and a per-instance bound on total agents: before real traffic.

## Tradeoffs & known limits

- **S3 margin.** The loop's average is about 76 % of capacity on paper against a bar of 65 %.
  Measured over 60 seeds, 68 to 75 % completed within 1 s, with peak backend utilization of 90
  to 96 % and no timeouts. It holds, but not by much.
- **S2 (b) against the loop.** Quoting promises at 0.7 x the limit **[decided]** protects them
  from one cut, at the price of quoting waits about 40 % longer than needed. Two cuts close
  together, which is what a real brownout looks like, still move promises, with a reason.
- **Queue jumping under overload.** With two lanes, about 30 % of the limit goes to callers who
  happen to arrive when a token is free, ahead of callers already waiting on a promise. Giving
  that share to the queue instead would cap throughput at 0.7 x the limit, about 53 % of
  capacity, and fail S3.
- **Cold start.** A herd is quoted against the limit in force when it arrives. `herd` runs at
  the starting limit of 80, where 1000 agents fit inside `max_wait_s`; at 2000 agents with cost
  2 they do not, and that run is cut off at the event cap.
- **Detecting an outage takes about 5 s.** Half of a 10 s window has to fail first. In `outage`
  about 340 calls fail before the block, none charged. A shorter window blocks sooner and trips
  more easily.
- **Brownout recovery.** After capacity falls from 100 to 40, timeouts stop 8 to 9 s later and
  57 to 69 % of the reduced capacity completes from then on (40 seeds); the limit then moves in
  a sawtooth between about 17 and 36 units/s. A few timeouts can recur as it probes upward.
- **Fast failures.** Failed calls are refunded and are not loop samples, so a backend that
  fails fast neither costs budget nor raises the limit; it also does not lower it.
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
- **The in-flight cap overrides a promise.** See Public exposure: a promise return is refused
  with a hint while 500 calls are running.
- **Memory in the worst case.** Agent ids are capped at 100,000 across all tasks, on the order
  of 10 MB (estimated, not measured). Before that cap the bound was a million. The limit has no
  ceiling.
- **Any visitor can evict other visitors' idle tasks,** by creating 1000 tasks or by registering
  100,000 agent ids; an evicted task answers 404 and its remaining budget is gone. Without
  accounts there is no way to tell visitors apart.
- **A2, A3 and A6 cannot be settled inside this prototype.** The backend is a model, no model
  ran in a real tool loop, and `cost` was never derived from a real query plan.
- A public service without accounts: anyone can create tasks and run scenarios, within the caps.
- Render's free tier sleeps when idle; a reviewer's first request is slow and state is reset.
- Gaps in the implementation rather than the design (client disconnects, overlapping health
  checks, the cost of a deep cut) are listed in `HANDOFF.md`.
