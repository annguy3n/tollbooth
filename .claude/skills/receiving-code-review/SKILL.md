---
name: receiving-code-review
description: Use when receiving code review feedback (from the user, a PR, or a review agent) before implementing any of it — especially if feedback is unclear or seems technically questionable.
---

# Receiving Code Review

Adapted from the `receiving-code-review` skill in [obra/superpowers](https://github.com/obra/superpowers) (MIT).

Review feedback is a technical claim to evaluate, not an instruction to obey or a social moment to manage.

## Response pattern

1. **Read** all feedback before reacting.
2. **Restate** each item in your own words. If any item is unclear, stop and ask about it *before implementing anything* — items are often related.
3. **Verify** each claim against the actual code (grep, read callers, run the test).
4. **Evaluate**: is it correct for *this* codebase, its Python version, its `DESIGN.md` invariants?
5. **Respond** with a technical acknowledgment or reasoned pushback.
6. **Implement** one item at a time, in this order: blocking (breakage, security) → simple (typos, imports) → complex (logic, refactors). Run `uv run python scripts/verify.py` after each blocking or complex item; simple items can share one run.

## Push back when the suggestion

- breaks existing behavior or a `DESIGN.md` invariant,
- comes from a reviewer missing context (say what the context is),
- adds a "professional" feature nothing uses (grep for callers first — YAGNI),
- is wrong for this stack or version,
- conflicts with a prior architectural decision (escalate to the user rather than silently choosing).

If you cannot verify a claim, say so explicitly instead of guessing.

## Tone

- No performative agreement ("You're absolutely right!", "Great catch!") and no thanks rituals.
- Correct feedback → "Fixed: <what changed>." Then move on.
- You pushed back and were wrong → state the correction factually, no long apology.
- On GitHub, reply in the inline comment thread, not as a top-level comment.

## Circuit breaker

If fixing review items produces two consecutive red gate runs (exit code 3), stop and surface the trade-off to the user. Do not keep editing.
