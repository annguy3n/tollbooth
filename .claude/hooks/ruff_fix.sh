#!/bin/sh
# PostToolUse entry point: run the hook with the project venv, or tell Claude why it can't.
py="$CLAUDE_PROJECT_DIR/.venv/bin/python"
if [ ! -x "$py" ]; then
  echo "ruff hook: $py not found. Run 'uv sync' in $CLAUDE_PROJECT_DIR." >&2
  exit 2
fi
exec "$py" "$CLAUDE_PROJECT_DIR/.claude/hooks/ruff_fix.py"
