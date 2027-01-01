# Repository Agents

Read-only role definitions for AI coding agents. Each file describes one
review mission: what to look for, how to gather evidence and how to report.

These files are harness-neutral Markdown and `AGENTS.md` is the entry point
every harness reads; it points here. Harnesses with native subagent support
can load these files directly; harnesses without one adopt the role inline
when `AGENTS.md` asks for a review. See `skills/README.md` for harness wiring.

## Agents

| File | Mission |
| --- | --- |
| `reviewer.md` | Correctness, regressions, compatibility, missing tests |
| `simplification-reviewer.md` | Enforces the simplify and fix-at-source rules in `AGENTS.md` |
| `opcua-compliance-reviewer.md` | OPC UA specification compliance via the reference MCP server |

## Conventions

- One file, one mission. Keep it short enough to load in a single context.
- Agents never edit files, commit, push or post comments.
- Frontmatter carries only `name` and `description`. Model choice, tool
  permissions and subagent wiring are harness configuration and stay outside
  this directory.
- Every agent states its output format and must separate confirmed findings
  from suspicions, and say what it could not verify.

## Adding or adjusting

1. One mission per file; reuse an existing agent instead of adding a near
   duplicate.
2. Describe triggers in the frontmatter `description` so harnesses can
   delegate automatically.
3. Update the table above and the index in `AGENTS.md` in the same change.
4. To remove an agent, delete its file and both index entries; nothing else
   depends on these files.