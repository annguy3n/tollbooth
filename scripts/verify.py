"""Quality gate with a 2-strike circuit breaker.

Runs format, lint, types and tests concurrently and reports every failing check at once,
so one run shows the agent everything it has to fix.

Strikes (`.verify_state.json`):
- A red run adds a strike unless it made progress: the set of failing checks shrank.
- Two strikes trip the breaker. It stays tripped (exit 3, nothing runs) until the user
  resets it, so an agent cannot quietly edit its way past the stop.
- Environment errors (tool missing, venv broken) exit 4 and never count.
- A green run, or state older than STALE_AFTER, resets the count.
- An unreadable state file counts as tripped: damage never silently clears a stop.
- Runs in one checkout take turns (`.verify_state.lock`), so two never interleave their
  reads and writes of the state and lose a strike; the OS drops the lock however a run ends.

History (`.verify_state.history`): every run appends one line (time, commit, outcome,
whether it added a strike, failing checks). `--stats` summarizes it per commit, so claims
about how the process works ("the breaker rarely trips") have numbers behind them.

Usage:
    uv run python scripts/verify.py          # check only
    uv run python scripts/verify.py --fix    # autofix lint, then format, then check
    uv run python scripts/verify.py --reset  # user only: clear a tripped breaker
    uv run python scripts/verify.py --stats  # summarize the gate history

Exit codes: 0 green, 1 red (strike 1), 3 breaker tripped, 4 environment error.
Stdlib only, so it works in any project without extra dependencies.
"""

import argparse
import contextlib
import importlib.util
import json
import os
import re
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
STATE_FILE = ROOT / ".verify_state.json"
LOCK_FILE = ROOT / ".verify_state.lock"
HISTORY_FILE = ROOT / ".verify_state.history"
# One history line per event. "blocked" is a run refused because the breaker was tripped.
OUTCOMES = ("green", "red", "tripped", "blocked", "env", "reset")
STAT_COLUMNS = ("runs", "green", "red", "strikes", "tripped", "blocked", "env", "reset")
STRIKE_LIMIT = 2
STALE_AFTER = 2 * 60 * 60  # seconds
STEP_TIMEOUT = 300  # seconds; pytest's faulthandler_timeout normally fires first
HEAD_LINES, TAIL_LINES = 15, 25

EXIT_OK, EXIT_FAILED, EXIT_TRIPPED, EXIT_ENV = 0, 1, 3, 4

TRIPPED_MESSAGE = (
    "CIRCUIT BREAKER TRIPPED: 2 consecutive verification failures. Stop editing, "
    "summarize root cause, and ask the user for architectural confirmation before "
    "attempting another fix."
)

# Tools run from the interpreter executing this script (the project venv under `uv run`),
# so a stale or foreign venv on PATH can never be what gets tested.
PY = (sys.executable, "-m")
# Property tests in the gate replay the same examples every run (a red gate is then the
# code, not luck); explore with random seeds outside it, e.g. a nightly job.
SEED = ("--hypothesis-seed=0",) if importlib.util.find_spec("hypothesis") else ()
CHECKS: dict[str, tuple[str, ...]] = {
    "format": (*PY, "ruff", "format", "--check", "."),
    "lint": (*PY, "ruff", "check", "--output-format=concise", "."),
    "types": (*PY, "mypy"),
    "tests": (*PY, "pytest", "--tb=short", *SEED),
}
# The module each check runs: "<python>: No module named <it>" means the venv is broken.
MODULES = {name: cmd[2] for name, cmd in CHECKS.items()}
FIXES: tuple[tuple[str, ...], ...] = (
    (*PY, "ruff", "check", "--fix", "--quiet", "."),
    (*PY, "ruff", "format", "--quiet", "."),
)


@dataclass(slots=True, frozen=True)
class Result:
    name: str
    returncode: int
    output: str

    @property
    def env_error(self) -> bool:
        """The tool itself is missing. A test importing a missing module is a red test."""
        module = MODULES.get(self.name)
        missing = module is not None and re.search(
            rf"^\S*: No module named {re.escape(module)}$", self.output, re.MULTILINE
        )
        return self.returncode == 127 or bool(missing)


@dataclass(slots=True, frozen=True)
class State:
    strikes: int = 0
    failing: frozenset[str] = frozenset()
    tripped: bool = False


def load_state() -> State:
    """Missing means clean; unreadable means tripped, so a damaged file can't clear a stop."""
    try:
        data = json.loads(STATE_FILE.read_text())
    except FileNotFoundError:
        return State()
    except (OSError, ValueError):
        return UNREADABLE
    try:
        tripped, strikes, updated = data["tripped"], data["strikes"], data["updated"]
        failing = data["failing"]
        if not (
            isinstance(tripped, bool)
            and isinstance(strikes, int)
            and isinstance(updated, int | float)
            and isinstance(failing, list)
            and all(isinstance(name, str) for name in failing)
        ):
            return UNREADABLE
    except (KeyError, TypeError):
        return UNREADABLE
    if time.time() - updated > STALE_AFTER and not tripped:
        return State()
    return State(strikes, frozenset(failing), tripped)


UNREADABLE = State(STRIKE_LIMIT, frozenset({"unreadable .verify_state.json"}), tripped=True)


def save_state(state: State) -> None:
    payload = {
        "strikes": state.strikes,
        "failing": sorted(state.failing),
        "tripped": state.tripped,
        "updated": time.time(),
    }
    # Write-then-rename: an interrupted write never leaves a truncated (so tripped) file.
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload) + "\n")
    tmp.replace(STATE_FILE)


def run(name: str, cmd: tuple[str, ...]) -> Result:
    # New session so a timeout kills the whole process tree, not just the top PID.
    proc = subprocess.Popen(
        cmd,
        cwd=ROOT,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        start_new_session=True,
    )
    try:
        out, _ = proc.communicate(timeout=STEP_TIMEOUT)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        out, _ = proc.communicate()
        return Result(name, 124, f"{out}\n[timed out after {STEP_TIMEOUT}s]")
    return Result(name, proc.returncode, out)


def clip(output: str) -> str:
    lines = output.strip().splitlines()
    if len(lines) <= HEAD_LINES + TAIL_LINES:
        return "\n".join(lines)
    hidden = len(lines) - HEAD_LINES - TAIL_LINES
    marker = f"... [{hidden} lines omitted] ..."
    return "\n".join([*lines[:HEAD_LINES], marker, *lines[-TAIL_LINES:]])


def next_state(previous: State, failing: frozenset[str]) -> State:
    progressed = bool(previous.failing) and failing < previous.failing
    strikes = previous.strikes if progressed else previous.strikes + 1
    return State(strikes, failing, tripped=strikes >= STRIKE_LIMIT)


def head() -> str:
    """The commit this run sits on, so history can be grouped by the slice being built."""
    try:
        out = subprocess.run(
            ("git", "rev-parse", "--short", "HEAD"),
            cwd=ROOT,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return "-"
    return out.stdout.strip() if out.returncode == 0 and out.stdout.strip() else "-"


def record(outcome: str, *, strike: bool = False, failing: Iterable[str] = ()) -> None:
    """Append one line to the history. A history that can't be written never fails the gate."""
    fields = (str(int(time.time())), head(), outcome, str(int(strike)), ",".join(sorted(failing)))
    try:
        with HISTORY_FILE.open("a") as handle:
            handle.write("\t".join(fields) + "\n")
    except OSError as exc:
        print(f"verify: cannot append to {HISTORY_FILE.name}: {exc}")


def summarize(lines: Iterable[str]) -> tuple[list[tuple[str, Counter[str]]], int]:
    """Tally history lines per commit, in the order commits first appear; count bad lines."""
    groups: dict[str, Counter[str]] = {}
    skipped = 0
    for line in lines:
        parts = line.rstrip("\n").split("\t")
        if len(parts) != 5 or not parts[0].isdigit() or parts[2] not in OUTCOMES:
            skipped += 1
            continue
        if parts[3] not in ("0", "1"):
            skipped += 1
            continue
        tally = groups.setdefault(parts[1], Counter())
        tally["runs"] += parts[2] != "reset"
        tally[parts[2]] += 1
        tally["strikes"] += int(parts[3])
    return list(groups.items()), skipped


def stats_report() -> str:
    try:
        lines = HISTORY_FILE.read_text().splitlines()
    except FileNotFoundError:
        return "verify: no gate history yet"
    except OSError as exc:
        return f"verify: cannot read {HISTORY_FILE.name}: {exc}"
    groups, skipped = summarize(lines)
    total: Counter[str] = sum((tally for _, tally in groups), Counter())
    rows: list[tuple[str, ...]] = [("on commit", *STAT_COLUMNS)]
    rows += [(commit, *(str(tally[c]) for c in STAT_COLUMNS)) for commit, tally in groups]
    rows.append(("total", *(str(total[c]) for c in STAT_COLUMNS)))
    widths = [max(len(row[i]) for row in rows) for i in range(len(rows[0]))]
    table = []
    for row in rows:
        label, *counts = row
        cells = [label.ljust(widths[0])]
        cells += [cell.rjust(width) for cell, width in zip(counts, widths[1:], strict=True)]
        table.append("  ".join(cells))
    title = "verify: gate history, grouped by the commit each run started from"
    note = [f"skipped {skipped} unreadable line(s)"] if skipped else []
    return "\n".join([title, *table, *note])


def announce_wait() -> None:
    print("verify: waiting for another verify run in this checkout to finish...", flush=True)


@contextlib.contextmanager
def locked() -> Iterator[None]:
    """Hold the checkout's gate lock for the whole run (POSIX; no lock on Windows)."""
    try:
        import fcntl
    except ImportError:  # Windows: no flock; concurrent runs are on the user, as before
        print("verify: no file locking on this platform; don't run two gates at once")
        yield
        return
    with LOCK_FILE.open("a") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            announce_wait()
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield  # released when the file closes, or by the OS if the process dies


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the quality gate.")
    parser.add_argument("--fix", action="store_true", help="autofix lint and format first")
    parser.add_argument("--reset", action="store_true", help="clear the breaker (user only)")
    parser.add_argument("--stats", action="store_true", help="summarize the gate history")
    args = parser.parse_args(argv)
    if args.stats:  # read-only: no lock, no run
        print(stats_report())
        return EXIT_OK
    try:
        with locked():
            return _run(args)
    except OSError as exc:  # can't even open or lock the file: the environment, not the code
        print(f"verify: cannot lock {LOCK_FILE.name}: {exc}")
        return EXIT_ENV


def _run(args: argparse.Namespace) -> int:

    if args.reset:
        save_state(State())
        record("reset")
        print("verify: circuit breaker reset")
        return EXIT_OK

    previous = load_state()
    if previous.tripped:
        record("blocked", failing=previous.failing)
        print(f"verify: breaker still tripped (failing: {', '.join(sorted(previous.failing))}).")
        print(TRIPPED_MESSAGE)
        return EXIT_TRIPPED

    if args.fix:
        for cmd in FIXES:
            run("fix", cmd)

    with ThreadPoolExecutor(max_workers=len(CHECKS)) as pool:
        results = list(pool.map(lambda item: run(*item), CHECKS.items()))

    failed = [r for r in results if r.returncode != 0]
    for r in results:
        print(f"[{'FAIL' if r.returncode else 'PASS'}] {r.name}", flush=True)
    for r in failed:
        print(f"\n--- {r.name}: exit {r.returncode} ---\n{clip(r.output)}", flush=True)

    if env_errors := [r.name for r in failed if r.env_error]:
        record("env", failing=env_errors)
        print(f"\nverify: environment error in {', '.join(env_errors)}; no strike recorded.")
        print("Run `uv sync` and retry; if it persists, report it to the user.")
        return EXIT_ENV

    if not failed:
        save_state(State())
        record("green")
        print("\nverify: all gates green")
        return EXIT_OK

    state = next_state(previous, frozenset(r.name for r in failed))
    save_state(state)
    outcome = "tripped" if state.tripped else "red"
    record(outcome, strike=state.strikes > previous.strikes, failing=state.failing)
    if state.tripped:
        print(f"\nverify: strike {state.strikes}/{STRIKE_LIMIT}\n\n{TRIPPED_MESSAGE}")
        return EXIT_TRIPPED
    progress = state.strikes == previous.strikes
    note = " (progress: fewer failing checks, no new strike)" if progress else ""
    print(f"\nverify: strike {state.strikes}/{STRIKE_LIMIT}{note}")
    return EXIT_FAILED


if __name__ == "__main__":
    sys.exit(main())
