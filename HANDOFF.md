# Tollbooth: handoff

Date: 2026-12-14. Stage: prototype. Branch: `main` (no other branches, nothing unmerged).

`DESIGN.md` holds the design and its architectural decisions. This file holds what was built,
how it was built and checked, and what is known to be missing.

## Where it runs

| | |
|---|---|
| Live URL | https://tollbooth-6n2d.onrender.com (dashboard at `/`, API reference at `/docs`) |
| Repository | `github.com/annguy3n/tollbooth`, branch `main` |
| Deployed commit | The commit that last changed this file (`git log -1 -- HANDOFF.md`). The last code change is the total agent cap, in that same commit. |
| Host | Render, free tier, one Docker instance, service id `srv-dcg3vjtbedkc73b95ffg` |

## Commands

Always through `uv`.

| Task | Command |
|---|---|
| Install | `uv sync` |
| Run the app locally (port 8000, or `PORT`) | `uv run tollbooth` |
| Full gate: format, lint, types, tests (10 seeds per scenario) | `uv run python scripts/verify.py` |
| The other 190 seeds per scenario (about 75 s) | `uv run pytest -m slow -q -p no:cacheprovider` |
| One test | `uv run pytest -k <name>` |
| Gate history | `uv run python scripts/verify.py --stats` |
| Deploy the current commit | `render deploys create srv-dcg3vjtbedkc73b95ffg --commit $(git rev-parse HEAD) --output json --confirm` |

## What was built

Slices in the order they shipped. All 200 seeds of every scenario pass at the last commit.

| Slice | Shipped | Checked by |
|---|---|---|
| 1. Thin admission decision on the public host (A1) | `POST /v1/tasks`, `GET /v1/tasks/{id}`, `POST /v1/tasks/{id}/calls` with the strict budget rule, the refusal schema, `/docs`, `/healthz`, Dockerfile, Render deploy | Ledger unit tests; seeded random interleavings (I1, I2); 50 concurrent subagents through the ASGI app; live check of `/docs` and a `budget_exhausted` refusal |
| 2. Promises | Two capacity lanes at a fixed limit; promises issued, redeemed, early, late, forfeited; `overloaded`, `cost_too_large` | Unit tests per kind; waiting the `retry_after` over HTTP with `FakeClock` |
| Refusal refactor | Flat refusal body; `promise_window_s` 5 s to 15 s | Refusal invariants enforced at construction |
| 3. Simulated backend and scenarios (S1, S2) | Backend model, stop at the hold (`estimate_exceeded`), discrete-event engine, checker, `fanout`, `herd` with the plain-limiter baseline, `POST /v1/scenarios/{name}/run` | 200 seeds; determinism (I7); fault injection for hang, timeout, failure, cancellation; a promise-breaking gate makes the checker fail |
| 5A. Dashboard | One static page, no build step: scenario tabs, KPI strip, criteria table, charts above a collapsible Numbers section, collapsible refusals | Page responds; manual browser checks of the live URL (dark mode, 800 px wide) |
| 4A. Feedback loop and overload (S3) | The loop, a limit the gate can change, `overload` with the no-admission-control baseline | Loop unit tests; 200 seeds |
| 4B. Brownout (S4a) | Promises moved or withdrawn on a cut (`capacity_reduced`), `brownout` | Rescheduling unit tests; I4; 200 seeds |
| 4D. Caps (I8) | Tasks, agents per task and across all tasks, lost-promise notes, in-flight calls, concurrent scenario runs | A test at each cap; live: 1,010 new agents on one task, 4 scenario runs at once |
| 4C. Outage (S4b) | The outage block, the health check, `backend_unavailable`, `outage` | Breaker unit tests; service tests with a switchable backend; 200 seeds |
| Scenario review | Brownout recovery numbers; `outage` at 1.5x capacity; the overload note; herd `cost` 1 to 2 | 200 seeds; live dashboard |
| Final review | Fixes: a timed-out health check reopened traffic; a call for an unknown task used up a health check; calls stopped at their estimate counted as completed work; failed calls counted as loop samples | A failing test first for each; 200 seeds |

Not built, by decision: slice 5B (live backend controls and live state on the dashboard), the
try-it panel (built, then removed), `DELETE /v1/tasks/{id}` and `task_closed`, the wait
endpoint, storage going down gracefully (S4 c).

## Codebase map

| File | What it is |
|---|---|
| `src/tollbooth/ledger.py` | Task budgets: `reserve` and `settle`, the caps (`Caps`), eviction. Synchronous. |
| `src/tollbooth/gate.py` | Capacity: the two lanes, promises, expiry, moving promises on a cut, revoking on an outage. Synchronous, takes `now`. |
| `src/tollbooth/controller.py` | The feedback loop: one limit, adjusted once per window from call latencies. |
| `src/tollbooth/outage.py` | The outage block (`Breaker`): when to block, who is the health check, when to reopen. |
| `src/tollbooth/refusals.py` | `Kind`, the `Refusal` type and one builder per kind. Invariants checked at construction. |
| `src/tollbooth/service.py` | `Admission.call`: the only async path. Decide, run on the backend, settle. |
| `src/tollbooth/backend.py` | The `Backend` protocol, the simulated model, and its live wrapper. |
| `src/tollbooth/scenarios.py` | The discrete-event loop, `_World` (the real core driven in simulated time), the five scenarios and their checks. |
| `src/tollbooth/api.py` | FastAPI app, request and response models, HTTP status per kind. |
| `src/tollbooth/dashboard.html` | The dashboard: one file, vanilla JS, served at `/`. |
| `src/tollbooth/clock.py`, `errors.py` | The `Clock` protocol and `SystemClock`; the error hierarchy under `TollboothError`. |
| `tests/fake_clock.py` | `FakeClock` for async tests. Never shipped in `src/`. |
| `scripts/verify.py` | The quality gate and its 2-strike circuit breaker. |
| `spike/` | Throwaway spike code. Git-ignored, outside the gate. |

## Async and clock invariants

- **The core never reads a clock.** `Ledger`, `Gate`, `Controller` and `Breaker` are synchronous
  and take `now` as an argument. Ruff bans raw `asyncio.sleep`, `asyncio.timeout`, `time.time`,
  `time.monotonic` and `time.sleep` outside `clock.py`.
- **One await per call.** In `Admission.call` everything before `await backend.run(...)` (task
  lookup, in-flight check, loop window, outage check, gate decision, budget hold, counter
  increment) runs with no `await` between the steps, so it is atomic on the event loop.
- **Cleanup runs once on every path.** The `finally` after the backend call decrements the
  in-flight counter and settles the hold on success, failure, timeout and cancellation.
- **Nothing runs in the background.** Promise expiry, the loop's windows and the outage check
  are evaluated lazily at the start of the next operation. There are no timers or owned tasks.
- **Only scenario runs leave the event loop.** `POST /v1/scenarios/{name}/run` is a sync handler
  on a worker thread; each run builds its own world and shares nothing with the live service
  except a non-blocking semaphore.
- **Scenarios never use `FakeClock`.** They run on a heap-based event loop from a seeded
  `random.Random`; a run is a pure function of name, seed and parameters.
- **State lives in the app.** `create_app` builds the ledger and admission; there are no
  module-level singletons. A restart loses everything.

## How the prototype was built: decisions

Process decisions, as opposed to the architectural ones in `DESIGN.md`.

| Decision | What was done |
|---|---|
| Time box | 5 hours, started 13:01 local. This handoff was written at about 4 h 10 m. |
| Slice order | 1, 2, 3, then 5A (a thin dashboard early, with a pause for review), 4A, 4B, 4D, 4C. Caps were moved ahead of outage because the service was public and unbounded until they existed. |
| Splitting slices | Slices 4 and 5 were split (4A loop and overload, 4B brownout, 4C outage, 4D caps; 5A dashboard, 5B live controls). |
| Commits and deploys | One slice per commit, pushed when the gate was green. Deployed by hand after each push. |
| Test tiers | 10 seeds per scenario in the gate; the other 190 marked `slow` and run before each slice was finished. |
| Tests first | A failing test before each behaviour and each bug fix. |
| Spikes | Hosting, refusals, waiting, the wait endpoint, and scenario speed on `FakeClock`. Results are in `DESIGN.md` under Spikes. |
| S3 and blind clients | S3 is measured with clients that wait as told. An exponential-backoff model of blind clients was tried, was worse, and was reverted. |
| Reclaiming no-show slots | Considered and not implemented. |
| Dashboard | Tabs instead of a dropdown, a KPI strip, charts above a collapsible Numbers section, collapsible refusals; the try-it panel was removed. |
| Scenario review | Herd `cost` limited to 1 to 2; `outage` raised to 1.5x capacity; brownout reports recovery; the overload description explains the 65 % target. |

## Scope cuts

| Cut | Why | Where it would come back |
|---|---|---|
| Slice 5B: `GET/PUT /v1/backend`, live state and controls | Out of scope by decision; the dashboard shows scenarios only | `DESIGN.md`, Later |
| Try-it panel | Removed: confusing next to the scenarios | The live API is in `/docs` |
| Wait endpoint | Validated by spike, deferred | `DESIGN.md`, Later |
| `task_closed`, `DELETE /v1/tasks/{id}` | Not needed for S1 to S4 | `DESIGN.md`, Later |
| S4 (c), storage going down | Needs durable storage; policy when it comes is fail closed | `DESIGN.md`, Later |
| Hint for repeat no-shows | Noted, not built | `DESIGN.md`, Later |

## Render quirks

- **Auto-deploy does not fire.** A push to `main` does not deploy. Run the deploy command above,
  then poll the URL for something only the new build serves.
- **A deploy takes about 2 to 3 minutes,** and the old build keeps serving until the new one is up.
- **The free tier sleeps when idle.** The first request afterwards is slow, and all state
  (tasks, promises, the limit) is gone.
- **One small instance.** The largest scenario took under 3 s there. Two scenario runs at once
  is the cap; a third gets a 429.
- **`PORT` comes from Render.** The app reads it and defaults to 8000.
- **The Dockerfile installs with `uv sync --locked --no-dev`.** Change dependencies with
  `uv add` so `uv.lock` stays in step, or the build fails.

## Verified

| Check | Layers exercised | Result at the last commit |
|---|---|---|
| `uv run python scripts/verify.py` | ruff format, ruff check, mypy strict, pytest (10 seeds per scenario) | Green |
| `uv run pytest -m slow` | The other 190 seeds of all five scenarios: real ledger, gate, controller, breaker and backend model, simulated time | Pass |
| Unit tests | Ledger, gate, refusals, controller, breaker, backend model | Pass |
| Service tests | Real `Admission` with fake backends (gated, hanging, failing, overrunning, switchable) on `FakeClock` | Pass |
| API tests | The FastAPI app through an in-process ASGI client; no network | Pass |
| Live checks during the build | Real HTTP to the Render URL: scenario runs for all five scenarios, same-seed runs identical, the agent cap (1,010 agents), the scenario-run cap, the dashboard in a browser | As reported per slice |

Nothing here is end to end in the strict sense: the backend is simulated everywhere.

Gate history: 27 runs, 25 green, 2 red (one strike on the design commit, one on a long line
while adding the total agent cap), never tripped.

## Known gaps

Open review findings, left untouched by decision:

1. **A client disconnect does not cancel the call.** The handler keeps running, the call
   completes and the task is charged. Cancelling the task that runs the call is tested and
   refunds in full, but nothing connects an HTTP disconnect to that cancellation.
2. **Health checks can overlap.** A check that takes longer than the 2 s interval (up to the 5 s
   call timeout) is still in flight when the next one is let through.
3. **A deep cut is quadratic in the number of promised slots.** Withdrawing a promise searches
   the slot queue, so a cut that withdraws many of about 1,700 slots does about a million steps
   on the event loop. Estimated at tens of milliseconds; not measured.

Not verified:

- The outage block, the in-flight cap and task eviction on the live service. The live backend
  never fails and the caps are far from reach, so these are covered by tests and scenarios only.
- Memory at the caps. 100,000 agent ids is estimated at about 10 MB; not measured.
- The dashboard in light mode, at narrow widths (brownout has six KPI cards), and its chart
  hover tooltips.
- No independent code review of slices 3 onward; each was re-read by the agent that wrote it.
- The 60 and 40 seed ranges quoted in `DESIGN.md` come from ad hoc runs, not from a kept test.

Other gaps:

- **I5 is tested at one fixed limit.** A seeded test runs 200 seeds of random arrivals and costs
  (`tests/test_gate.py`); cuts are covered by single-case unit tests, not over random limits.
- **Agent ids are capped at 100,000 across all tasks** (added last, after the owner asked). One
  more evicts the oldest idle task and its ids, never the caller's own task. Covered by unit
  tests only; not provoked on the live service.
- **Task eviction is shared.** Any visitor who creates 1000 tasks, or registers 100,000 agent
  ids, evicts other visitors' idle tasks; those then answer 404.
- **Refusal text is unpolished.** Unrounded floats (`retry_after_s: 0.0178...`), "needs 1 units".
- **The limit has no ceiling** and climbs by 1 unit/s whenever more than half of it is used.
- **`herd` at 2000 agents with cost 2 is cut off** at the 60,000-event cap; its checks pass on
  what ran and the run is flagged `stopped_early`.
- **Three refusal kinds never occur in a scenario:** `cost_too_large`, `too_many_agents`,
  `too_many_in_flight`. Unit tests only.
- **The overload note on the dashboard is long** and shows backticks literally.

Deliberate shortcut in the code (`grep -rn "shortcut:" src`): one, in `gate.py`, where a moved
slot's accrual is re-spread over its new span, which slightly understates the immediate lane's
spare capacity while that slot is under way.

Deviations from `DESIGN.md`: none outstanding. The design was synced to the shipped code on
2026-12-14; what was designed and not built is listed under Scope cuts.

Questions the agent asked that were never answered: none.

## Owner's judgment

In the owner's words (2026-12-14), in the order given. The owner asked for three top risks and
gave five items; the agent has read the first three as the top risks and all five as what this
needs before real users. The owner gave no ranking by blast radius beyond the order.

1. Outage behavior is verified by tests and not actual backend faults.
2. We haven't built out durable storage yet.
3. Still need to add auth.
4. Still need to add quotas and rate limiting on our own endpoints.
5. Real world validation, such as running against real databases and MCP servers and running a
   multi-turn eval loop.

Anything in the facts above the owner disagrees with: nothing stated. The owner asked whether
agent ids are evicted like tasks; they were not, and a cap across all tasks was then added at
the owner's request (see Known gaps).
