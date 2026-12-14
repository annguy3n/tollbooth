# tollbooth

Prototype

## Quick start

```sh
uv sync
make verify          # format, lint, types, tests
claude               # start Claude Code from THIS folder, or the hook and commands won't load
```

In Claude Code: `/spec <idea>` → `/slice 1` → `/self-review` → commit → `/slice 2` … → `/handoff` when you stop

`make help` lists everything else. Engineering rules for agents live in `AGENTS.md`.

## Circuit breaker

`scripts/verify.py` stops an agent that keeps failing. A red run adds a strike unless its failing checks are a strict subset of the last run's; two strikes trip it.

| Exit | Meaning |
|---|---|
| 0 | All green; strikes reset |
| 1 | Red, strike 1. Output shows every failing check |
| 3 | Tripped. The agent must stop and ask you. Nothing runs until `make reset` |
| 4 | Environment problem (run `uv sync`); never a strike |

## Template

Generated from the forge template. Pull later template improvements with `make update-template` (commit your work first).
