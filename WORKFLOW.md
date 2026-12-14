# Workflow

The steps behind the slash commands. Each command is a short entry point to one section here, so the steps live in the repository and change through review like any other rule. "The owner" is the person running the session; "the agent" is the coding agent.

`/spec` → `/slice <n>` → `/self-review` → commit → … → `/handoff` at the end of a session.

## Spec

Co-design a concise `DESIGN.md` for the feature or system given.

Do **not** write application code in this step. If the owner asks for a spike, its throwaway code goes in `spike/`.

### Process

1. Read `AGENTS.md`, any existing `DESIGN.md`, and the code that the feature touches.
2. **Start from the owner's assumptions that could kill the idea;** ask for them if they weren't given. Add one only if it could also kill the idea and is missing.
3. **Spikes only when the owner asks.** Throwaway code goes in `spike/` (git-ignored, outside the gate). Report each assumption as confirmed, refuted or unknown, with the evidence; if one is refuted, stop and discuss it before designing.
4. Ask only the questions whose answers change the design; for everything else, state the default. Ask whether the stage is `prototype` or `production` (default `prototype`). Use the owner's success criteria as given.
5. Draft `DESIGN.md`. It opens with a `Stage: prototype` or `Stage: production` line. Next comes a summary of 10 lines or fewer (goal, success criteria, what slice 1 proves), so a reader can stop there. There is no total line limit; instead a `prototype` has at most 8 invariants and 5 slices, and anything beyond the sections below goes in **Later**.

   Every stage has these sections:

   - **Goal & non-goals** — 3–5 bullets each. Non-goals are as important as goals.
   - **Success criteria** — the owner's, from step 4: the measurable result that decides whether this is worth continuing (e.g. "8 of 10 sample tasks complete", "p95 under 50 ms").
   - **Assumptions** — one line each: confirmed (and how), refuted, or untested. Untested ones are also listed under Open questions / risks.
   - **System invariants** — properties that must always hold (e.g. "a job is acknowledged at most once"). Each must be testable; note how. A `prototype` keeps the few the success criteria depend on.
   - **Vertical slices** — 3–5 numbered slices. Each is end-to-end thin, independently shippable and testable, and lists: scope, acceptance criteria, tests (unit, plus fault-injection where the slice adds I/O or concurrency). **Slice 1 proves the riskiest remaining assumption end to end**, through the real external interface where there is one, as thinly as possible; plumbing that doesn't serve it waits for a later slice.
   - **Later** — everything deferred, each item with the evidence that would bring it back (e.g. "first input over 10 MB" → streaming).
   - **Open questions / risks**.

   `production` adds:

   - **Domain model & error taxonomy** — core types (frozen dataclasses / Protocols) and the exception hierarchy rooted at one package error.
   - **Failure modes** — table of `failure | detection | handling | test strategy` covering timeouts, partial failure, cancellation, bad input, dependency outages, and restarts.
   - **Concurrency model** (if anything runs concurrently) — what runs concurrently, who owns each task (`TaskGroup` boundaries), shared state (ideally none), backpressure, cancellation and shutdown semantics.
   - **Injected seams** — clocks, RNG, transports, storage: the Protocols tests will fake.

6. Show the owner the draft and wait for confirmation before marking it final. The next step is slice 1.

## Slice

Implement one slice from `DESIGN.md`, and only that slice.

### Rules

- If `DESIGN.md` is missing or the slice is ambiguous, stop and ask (or suggest `/spec`).
- Before writing code, list every deviation from `DESIGN.md`, riskiest first, and ask the owner to approve them. Changes to tests or success criteria are asked separately, never inside the list. Build only what is approved; if the plan changes later, list the change before building on it.
- Before committing, run `/code-review` on this slice's diff if it touches a security boundary or a core invariant.
- Start from a clean tree: if `git status --short` shows changes, stop and ask whether to commit the previous slice first. One slice per commit.
- Touch only what the slice needs. Anything else you notice goes in your final report, not in the diff.
- Follow `AGENTS.md`: stdlib first, injected seams, explicit error taxonomy, strict typing.

### Steps

1. **Restate** the slice's scope and acceptance criteria in 3–5 bullets. Read the code it touches.
2. **Tests first (red).** Write deterministic tests in `tests/` covering:
   - unit behavior for each acceptance criterion,
   - if the slice adds I/O or concurrency, at least one fault-injection case (timeout, hang, cancellation, partial failure, injected transport error) using fake clocks / seeded RNG / in-memory transports.
   Run `uv run pytest -k <slice tests>` and confirm they fail for the right reason.
3. **Implement (green)** the minimum that satisfies the tests.
4. **Verify:** `uv run python scripts/verify.py` (use `--fix` for formatting/autofixable lint). Read the output.
   - On a failure, fix the root cause, not the symptom.
   - Exit 3 / `CIRCUIT BREAKER TRIPPED`: stop editing, summarize the root cause and options, and ask the owner how to proceed. Do not reset it yourself.
   - Exit 4 (environment error): run `uv sync` once; if it persists, report it. This never counts as a strike.
5. **Self-review** the change set: `git status --short`, read every new (`??`) file in full, and `git diff HEAD` for edits. Look for dead code, missing error paths, untested branches and scope creep.
6. **Report** with:
   - what changed (files, one line each),
   - the verify output summary (must be green),
   - what you did not check / residual risks,
   - a ready-to-use atomic commit message:

     ```
     feat(<scope>): <imperative summary, ≤72 chars>

     <why this slice exists, key decisions, invariants now enforced>

     Slice: <n>/<total> of DESIGN.md
     ```

Do not commit unless the owner asks.

## Self-review

Review target: the one given (`uncommitted`, `staged`, `branch` or a path); none given means everything since the last commit.

1. Collect the change set:
   - `git status --short` lists it. **Read every untracked (`??`) file in full**: in a greenfield slice most of the code is new, and `git diff` never shows it.
   - `git diff HEAD` for modified tracked files (`staged` → `git diff --cached`; `branch` → `git diff main...HEAD` plus untracked files).
2. Read the surrounding code as well: callers, callees, tests. Never review a diff in isolation.
3. Check, in priority order:
   1. **Correctness**: logic errors, broken `DESIGN.md` invariants, wrong edge cases.
   2. **Error handling**: swallowed exceptions, bare `except`, missing `from exc`, errors outside the domain taxonomy.
   3. **Concurrency**: tasks not owned by a `TaskGroup`, missing timeouts, blocking calls in `async def`, cancellation leaks, shared mutable state.
   4. **Security / trust boundaries**: unvalidated input, injection, secrets in code or logs.
   5. **Untested risk**: branches, parsers, money or security logic without a test; nondeterministic tests.
   6. **What to cut**: code that need not exist, reimplemented stdlib, speculative abstractions.
4. For each finding give: `file:line` · what the code does · what goes wrong (concrete scenario) · the fix · cost of skipping it. Rank by severity. Drop anything you cannot back with a concrete scenario.
5. Run `uv run python scripts/verify.py` and include its result.
6. Do not edit code. End with a one-line verdict: ship / ship after fixes / rethink.

## Handoff

Prepare a handoff for the engineer who picks this project up next.

Don't edit code in this step.

### 1. Gather the facts

- Run `uv run python scripts/verify.py` and record the result, plus the gate history from `uv run python scripts/verify.py --stats`.
- Record the branch, `git status --short`, any unmerged branches and any uncommitted files.
- List what was verified and how: each test suite or run, and which layers it exercised (real or fake client, server, network). Don't call anything end to end unless the real program ran against real inputs and the real external systems it depends on, with nothing faked.
- List what was not verified, open review findings, deviations from `DESIGN.md`, and deliberate shortcuts (`grep -rn "shortcut:" src`).
- List questions the agent asked that the owner never answered.

State facts only. Don't rank risks or suggest next steps.

### 2. Ask the owner for the judgment

Show the owner the facts, then ask, and wait for the answers:

1. The top three risks, ranked by blast radius, and why.
2. What this needs before real users touch it.
3. Anything in the facts they disagree with.

The owner writes these answers. Offer the agent's view only when asked, after the owner's.

### 3. Write `HANDOFF.md`

Write `HANDOFF.md` at the project root: the date and commit, the facts from step 1, the owner's risks and "before real users" answer in their words, and the open questions. Show it to the owner, and commit only if asked.
