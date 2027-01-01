# Repository Skills

Task-specific procedures as `SKILL.md` files with `name` and `description`
frontmatter. A skill is a procedure the agent follows for one task; the roles
in `agents/` can load them. `AGENTS.md` is the entry point every harness
reads; it points here. Check whether a matching skill applies before starting
the task, and follow it.

## Skills

| File | Use when |
| --- | --- |
| `code-review/SKILL.md` | Reviewing a diff, branch or pull request |
| `simplify/SKILL.md` | Simplifying or refactoring recently changed code |
| `opcua-spec-check/SKILL.md` | Checking protocol behavior against the OPC UA specification |

## Conventions

- One task per skill. Keep the workflow a short numbered list plus a report
  format; skills are read on demand, so every line costs context.
- Skills encode repository specifics (commands, file layout, compatibility
  rules), not generic advice.
- A skill states what to do when its prerequisites are unavailable (for
  example a missing MCP server): say so and stop, never fill gaps from memory.

## Harnesses

The files are plain Markdown and need no conversion. Harnesses that read
`AGENTS.md` (Codex, OpenCode, Cursor, the Copilot coding agent, and others)
follow the pointers directly; a harness without native skill support reads the
file and follows it like any instruction. For native discovery:

- **Claude Code:** load `AGENTS.md` via a `CLAUDE.md` containing `@AGENTS.md`;
  copy a skill directory to `.claude/skills/<name>/` and an agent file to
  `.claude/agents/<name>.md`. The frontmatter is already compatible; add
  `tools:` and `model:` in the `.claude` copy, not in this directory.
- **OpenCode:** register agents and skills from the project- or user-level
  harness configuration; the frontmatter is already compatible. Add `mode`,
  `model` and a `permissions` block there, not in this directory.

Project-level directory names differ between harness versions; verify against
the harness documentation when wiring them up.

## Adding or adjusting

1. One task per skill, named after the task (`simplify/`, not `cleanup/`).
2. Update the table above and the index in `AGENTS.md` in the same change.
3. To remove a skill, delete its directory and both index entries; nothing
   else depends on these files.