"""PostToolUse hook: autofix + format the Python file Claude just edited.

Only touches files inside this project (never .venv or other repos). Exits 2 with the
remaining problems on stderr so Claude sees them; exits 0 when there is nothing to report.
Unused imports (F401) are neither removed nor reported here: an import added in one edit
is usually used by the next. The full gate still catches imports that stay unused.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

MAX_LINES = 20
RUFF = (sys.executable, "-m", "ruff")


def ruff(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*RUFF, *args], capture_output=True, text=True, check=False)


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError:
        return 0
    raw = payload.get("tool_input", {}).get("file_path", "")
    project = Path(os.environ.get("CLAUDE_PROJECT_DIR", ".")).resolve()
    path = Path(raw).resolve() if raw else None
    if (
        path is None
        or path.suffix not in {".py", ".pyi"}
        or not path.is_file()
        or not path.is_relative_to(project)
    ):
        return 0

    target = str(path)
    ruff("check", "--fix", "--unfixable", "F401", "--force-exclude", "--quiet", target)
    ruff("format", "--force-exclude", "--quiet", target)
    report = ruff("check", "--ignore", "F401", "--force-exclude", "--output-format=concise", target)
    if report.returncode == 0:
        return 0
    if report.returncode >= 2:  # ruff itself failed (bad config, crash), not a lint finding
        print(f"ruff hook: ruff error, not a problem in {raw}:\n{report.stderr}", file=sys.stderr)
        return 2
    lines = report.stdout.strip().splitlines()[:MAX_LINES]
    print(f"ruff: unfixable issues in {raw}:\n" + "\n".join(lines), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
