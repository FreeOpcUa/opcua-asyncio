---
name: code-review
description: Review a diff, branch or pull request for correctness, regressions, compatibility and missing tests
---

## Workflow

1. Identify exactly what is under review: base, head commit and the full diff.
   Read the surrounding code, not only the changed lines.
2. Read the project's conventions (`AGENTS.md`, contribution guide, lint
   config).
3. Check, in order:
   - Correctness and edge cases.
   - Regressions and backward compatibility: public API and wire-level
     behavior, status codes, subscription lifecycle. Changes to generated
     protocol code belong in the generator or its input, not in
     `asyncua/ua/uaprotocol_auto.py` directly.
   - Async safety: no blocking the event loop, correct cancellation and task
     cleanup, no unmanaged background tasks, race conditions or arbitrary
     sleeps.
   - Error handling and unsafe handling of untrusted input.
   - Platform and environment differences.
   - Tests: a bug-specific regression test should fail for the reported reason
     without the fix, where practical. Tests that pass before and after can
     still protect unchanged behavior, compatibility or refactoring; do not
     treat them as proof that a bug was fixed. Never accept weakened or
     removed tests.
4. Apply the simplify gate from `AGENTS.md`: is there a simpler solution, and
   is any part of the change a workaround for a bug that should be fixed at
   its source? Report it even when the code is correct.
5. Compare commit messages and descriptions against what the code really
   does.
6. When independent review is available, delegate to the read-only agents in
   `agents/` (`reviewer` and `simplification-reviewer`, plus
   `opcua-compliance-reviewer` for protocol-level changes) and verify their
   findings yourself.

## Report

Before reporting a finding, check the surrounding code and identify a concrete
trigger and outcome; explain why an existing guard does not prevent it. Report
findings in severity order with file and line, what is wrong, why it matters
and a suggested fix. Separate confirmed problems from suspicions and state
what could not be verified. If nothing significant is found, say so.