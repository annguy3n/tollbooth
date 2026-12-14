# AGENTS.md: Engineering Standards

Single source of truth for every coding agent. `CLAUDE.md` and `GEMINI.md` are symlinks to this file. The slash commands, hook and skill in `.claude/` are Claude Code only.

## Commands

Always go through `uv`. Never use bare `pip`, `python`, `pytest`, or `mypy`.

| Task | Command |
|---|---|
| Full quality gate | `uv run python scripts/verify.py` |
| Gate with autofix | `uv run python scripts/verify.py --fix` |
| Gate history (runs, strikes, trips per commit) | `uv run python scripts/verify.py --stats` |
| One test | `uv run pytest -k <name>` |
| Coverage | `uv run pytest --cov --cov-report=term-missing` |
| Add a dependency | `uv add <pkg>` / `uv add --dev <pkg>` |
| Run the app | `uv run tollbooth` |

The gate runs `ruff format --check`, `ruff check`, `mypy --strict` and `pytest` (warnings are errors, hung tests fail after 30 s) concurrently and reports every failing check at once.

## Architecture & Code Style

- **Python 3.12+ and the stdlib first.** Use `type` aliases, `Protocol`, `@dataclass(slots=True, frozen=True)`, `asyncio.TaskGroup`, `match`. Add Pydantic (`uv add pydantic`) only when you first parse untrusted external input; never for internal value objects.
- **Zero global mutable state.** Inject clocks, `random.Random` instances and I/O transports through `Protocol` interfaces so tests are deterministic. No module-level singletons, caches, or connections.
- **Time goes through `Clock`** (`src/tollbooth/clock.py`; ruff bans raw `asyncio.sleep`/`asyncio.timeout`/`time.time`/`time.monotonic`/`time.sleep` elsewhere). Use `clock.now()` (wall time) only for deadlines that must survive a restart. Tests use `FakeClock` (`tests/fake_clock.py`; test fakes never ship in `src/`) and `await clock.advance(...)`, never real sleeps.
- **Errors are explicit.** Errors that callers are meant to catch subclass `TollboothError` (`errors.py`); stdlib `ValueError`/`TypeError` are fine for misuse of an API. Catch specific exceptions. A catch-all (`except Exception:`) is allowed only at a process boundary (CLI entry point, request handler, worker loop), and it must log or re-raise, never swallow; bare `except:` is never allowed. When a caller treats a failure as a normal case, such as one item in a batch failing, return a result type instead of raising: a union of frozen dataclasses, such as `type Fetched = Page | FetchFailed`, that the caller handles with `match`. Always chain with `raise ... from exc`.
- **Strict typing is not negotiable.** No `Any`, no `# type: ignore` without an error code and a one-line reason. Ruff and mypy enforce this.
- **Async hygiene.** No blocking calls inside `async def`; every task is owned by a `TaskGroup` (`asyncio.gather` and `wait_for` are banned by lint); every external wait has a timeout.
- **Edits fail loudly.** Prefer exact-match edits. A scripted edit (sed, a search-and-replace script) must check that every pattern matched exactly once and abort otherwise; a replacement must never silently do nothing. Formatters, including the post-edit hook, rewrite files, so re-read a region before editing it again.

## Write Less Code (decision ladder)

Before writing new code, read the code the change touches and trace the real flow. Then stop at the first rung that holds:

1. Does this need to exist at all?
2. Is it already in this codebase?
3. Does the stdlib do it?
4. Does an installed dependency do it?
5. Can it be one line?
6. Only then: the minimum that works, plus a test if it has logic.

Never cut validation at trust boundaries, error handling, security, or data-loss protection to save lines. Mark deliberate shortcuts with a `# shortcut:` comment so they can be found later (`grep -rn "shortcut:" src`).

## Testing

- **Red → green → refactor.** For bug fixes, write the failing test first and watch it fail for the right reason.
- Tests are deterministic: `FakeClock`, seeded RNGs, in-memory transports. No real network, no `sleep` for synchronization.
- Code that does I/O or runs concurrently gets at least one fault-injection test (hang, cancellation, partial failure, timeout), and concurrency claims get a test that a sequential implementation would fail.

## Debugging

Find the root cause before proposing a fix: reproduce → read the full error → form one hypothesis → test it minimally. Do not stack speculative fixes.

Reproduce failures exactly: when a test prints a failing input or counterexample, replay it verbatim (copy it; don't retype it) and read the full trace before forming the hypothesis.

## Verification Discipline

- **Evidence before claims.** Never say a task or slice is done, fixed, or passing without a fresh green run of `uv run python scripts/verify.py` in the current session, with its output read. "Should work" or "probably fixed" means you haven't verified.
- **The 2-strike circuit breaker.** A red run adds a strike unless its failing checks are a strict subset of the last run's (fixing lint while tests still fail is progress; swapping a lint failure for a format failure is not). On exit `3` (`CIRCUIT BREAKER TRIPPED`): stop editing, summarize the root cause and the trade-offs, and ask the user for architectural confirmation. The breaker stays tripped until the user approves `verify.py --reset`; never reset it, delete `.verify_state.json`, or work around it yourself.
- **Exit `4`** is an environment problem (a gate tool itself missing, broken venv), not a strike: run `uv sync` once, then report it. A test that imports a module you haven't written yet is a red test and does strike.
- **Size the checks to the change.** The gate runs every time. Slower suites (long property tests, integration, end-to-end) run when the change touches what they exercise, and before a commit that does; in a `prototype`, once per milestone is enough. Say which ones you ran and which you skipped.
- End every task report with what you did **not** check and any residual risk.

## Escalate design decisions

Some decisions are the user's, not yours. Stop and ask before building, never decide alone and record it afterwards, when a change would:

- weaken or reinterpret an invariant or decision in `DESIGN.md`, even if the alternative seems equivalent or better;
- touch a security boundary: authentication, authorization, isolation, secrets, cryptography, or how data is stored or deleted;
- risk losing or corrupting data;
- weaken, replace or remove a test, a success criterion or an acceptance check;
- change the `Stage:` in `DESIGN.md`.

Ask about each of these on its own, with the options, their trade-offs and your recommendation. Never fold one into a batch of routine items.

Every other departure from the plan goes in the one deviations list the Slice workflow asks for. Writing a deviation down documents it; it doesn't replace asking.

## Workflow

`/spec` → `/slice <n>` → `/self-review`, and `/handoff` at the end of a session. The steps live in `WORKFLOW.md`; the slash commands are short entry points to it. The `Stage:` line in `DESIGN.md` (`prototype` or `production`) sets how much design and review they ask for; the rules in this file apply at every stage.

Handle review feedback with the `receiving-code-review` skill: verify each claim against the code before acting on it, and push back with technical reasons when it's wrong.

Commits: one slice per commit, Conventional Commits style (`feat:`, `fix:`, `refactor:`, `test:`, `chore:`). Never commit with a red gate.

Status updates are short: what's done, what's running, what's next, and an ETA for the next checkpoint. Say so when a long-running check stands between the user and the next result.
