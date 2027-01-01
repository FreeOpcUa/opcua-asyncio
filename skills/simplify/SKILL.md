---
name: simplify
description: Simplify recently changed code while preserving behavior, following the simplify and fix-at-source rules in AGENTS.md
---

## Workflow

1. Limit the pass to the code the branch recently changed, unless asked to do
   more.
2. Look for reuse before new code: existing helpers in this repository, the
   standard library, and patterns already used elsewhere. Remove one-use
   abstractions, parameters that never vary, dead code, and new dependencies
   for what existing code already does.
3. If the change works around a bug in other code, stop and report where the
   source is instead of simplifying the workaround; fixing that source is a
   separate, scoped decision.
4. Preserve behavior and public APIs. Never weaken or delete tests to make a
   simplification pass.
5. Verify with the project tooling: `uv run ruff format .`,
   `uv run ruff check .`, `uv run mypy asyncua tests`, then the focused tests
   and the full suite.
6. Review the final diff for unintended changes.

## Report

State what was simplified or removed, roughly how much code that removes or
reuses, and which existing tests prove the behavior is preserved. Report
anything you could not verify.