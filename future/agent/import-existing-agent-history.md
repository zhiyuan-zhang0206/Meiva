# Import an existing agent's history into Meiva

Not built. It waited for the repository to be public, and it now is.

## Why

A user who comes from Claude Code or Codex already has months of context: transcripts, `CLAUDE.md` and `AGENTS.md`
conventions, preferences per project, facts learned the hard way. The
[migration guides](../../meiva_builtins/skills/platform/meiva-guide/onboarding/migrate-from) carry over settings. The
history itself stays behind, and the user teaches it again by hand in the first hour.

## Shape

A demo script, not framework code: a Meiva agent doing a task with the SDK it has.

- Point it at the local history (`~/.claude/`, `~/.codex/`).
- It reads, distills and writes to memory: durable preferences, conventions per project, recurring commands and their
  quirks. It does not copy in bulk; memory must not become a transcript archive.
- It reports what it wrote, so that the user corrects it before trusting it.

## Scope

One direction, run once, at onboarding. It is not a sync, a live bridge, or an import format with a compatibility
contract.
