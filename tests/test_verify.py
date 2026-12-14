"""The quality gate's own rules (scripts/verify.py)."""

import importlib.util
import json
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _verify() -> ModuleType:
    spec = importlib.util.spec_from_file_location("verify", ROOT / "scripts" / "verify.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


verify = _verify()


@pytest.mark.parametrize(
    ("name", "output", "env"),
    [
        ("types", "/venv/bin/python3: No module named mypy\n", True),
        ("tests", "/venv/bin/python3: No module named pytest\n", True),
        # A test importing a module that isn't written yet is a red test, not the venv.
        ("tests", "E   ModuleNotFoundError: No module named 'app.missing'\n", False),
        ("types", "error: No module named 'app.missing'  [import-not-found]\n", False),
    ],
)
def test_only_a_missing_tool_is_an_environment_error(name: str, output: str, env: bool) -> None:
    assert verify.Result(name, 1, output).env_error is env


def test_a_missing_executable_is_an_environment_error() -> None:
    assert verify.Result("lint", 127, "").env_error


def test_a_malformed_state_file_keeps_the_breaker_tripped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / ".verify_state.json"
    monkeypatch.setattr(verify, "STATE_FILE", state)
    for garbage in ("{not json", json.dumps({"strikes": "two"}), "[]"):
        state.write_text(garbage)

        assert verify.load_state().tripped


def test_no_state_file_starts_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(verify, "STATE_FILE", tmp_path / ".verify_state.json")

    assert verify.load_state() == verify.State()


def test_state_round_trips_and_leaves_no_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(verify, "STATE_FILE", tmp_path / ".verify_state.json")
    state = verify.State(1, frozenset({"tests"}), tripped=False)

    verify.save_state(state)

    assert verify.load_state() == state
    assert [p.name for p in tmp_path.iterdir()] == [".verify_state.json"]


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, commit: str = "abc1234") -> Path:
    """Point the gate's state, lock and history at tmp_path, with a fixed commit."""
    monkeypatch.setattr(verify, "STATE_FILE", tmp_path / ".verify_state.json")
    monkeypatch.setattr(verify, "LOCK_FILE", tmp_path / ".verify_state.lock")
    history = tmp_path / ".verify_state.history"
    monkeypatch.setattr(verify, "HISTORY_FILE", history)
    monkeypatch.setattr(verify, "head", lambda: commit)
    return history


def _fake_checks(monkeypatch: pytest.MonkeyPatch, failing: set[str]) -> None:
    def run(name: str, cmd: tuple[str, ...]) -> object:
        return verify.Result(name, 1 if name in failing else 0, "")

    monkeypatch.setattr(verify, "run", run)


def test_every_run_is_recorded_with_its_outcome_and_strike(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    history = _isolate(tmp_path, monkeypatch)
    _fake_checks(monkeypatch, {"lint", "tests"})
    assert verify.main([]) == verify.EXIT_FAILED  # strike 1
    _fake_checks(monkeypatch, {"tests"})
    assert verify.main([]) == verify.EXIT_FAILED  # progress: no new strike
    assert verify.main([]) == verify.EXIT_TRIPPED  # strike 2
    assert verify.main([]) == verify.EXIT_TRIPPED  # refused while tripped
    assert verify.main(["--reset"]) == verify.EXIT_OK
    _fake_checks(monkeypatch, set())
    assert verify.main([]) == verify.EXIT_OK

    rows = [line.split("\t")[2:] for line in history.read_text().splitlines()]
    assert rows == [
        ["red", "1", "lint,tests"],
        ["red", "0", "tests"],
        ["tripped", "1", "tests"],
        ["blocked", "0", "tests"],
        ["reset", "0", ""],
        ["green", "0", ""],
    ]


def test_stats_group_by_commit_and_skip_damaged_lines() -> None:
    lines = [
        "100\taaa1111\tred\t1\tlint",
        "101\taaa1111\tgreen\t0\t",
        "not a history line",
        "102\tbbb2222\ttripped\t1\ttests",
        "103\tbbb2222\treset\t0\t",
        "104\tbbb2222\tgreen\t2\t",  # strike flag must be 0 or 1
    ]

    groups, skipped = verify.summarize(lines)

    assert skipped == 2
    assert [commit for commit, _ in groups] == ["aaa1111", "bbb2222"]
    first, second = (tally for _, tally in groups)
    assert (first["runs"], first["red"], first["green"], first["strikes"]) == (2, 1, 1, 1)
    assert (second["runs"], second["tripped"], second["reset"]) == (1, 1, 1)


def test_stats_without_history_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _isolate(tmp_path, monkeypatch)

    assert verify.main(["--stats"]) == verify.EXIT_OK
    assert "no gate history yet" in capsys.readouterr().out


def test_concurrent_runs_wait_for_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two gate runs in one checkout never interleave, so neither loses the other's strike."""
    import fcntl
    import threading

    _isolate(tmp_path, monkeypatch)
    lock_file = tmp_path / ".verify_state.lock"
    waiting = threading.Event()
    monkeypatch.setattr(verify, "announce_wait", waiting.set)
    done: list[int] = []

    with lock_file.open("w") as other:  # another verify run holds the lock
        fcntl.flock(other, fcntl.LOCK_EX)
        runner = threading.Thread(target=lambda: done.append(verify.main(["--reset"])))
        runner.start()
        assert waiting.wait(timeout=10), "the second run didn't wait for the lock"
        assert done == []  # still blocked while the other run holds it
    runner.join(timeout=10)  # the other run's lock is released when its file closes

    assert done == [verify.EXIT_OK]
