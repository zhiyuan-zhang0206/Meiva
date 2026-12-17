---
name: packages
description: "Explains the Meiva skills load dir. Use when adding, updating, disabling, or removing a skill on a machine."
---

# Packages — Skills

Skills and MCP servers are Meiva's extension boundary. There is no install
registry and no installer command: the skills load dir is plain files, and every
change takes effect at the next skill scan — **no restart needed**.

This skill is the load-dir reference. When the job is "the user wants a
capability, find something and get it working", read
`meiva.help(meiva.skills.meiva_guide.packages.install)` instead — it owns the whole flow
(find candidates, confirm, add, verify with a test agent, judge). MCP servers
are in `meiva.help(meiva.skills.meiva_guide.mcp)`.

## Skill (Reusable Instruction Pack)

A **skill** is a reusable instruction pack — you read and follow it, it is not
code. `meiva.help(meiva.skills.<name>)` shows its description and SKILL.md path; read that
file. All skills form a namespace
tree mirroring the folder structure (top-level bare, nested as `a.b.name`).
Python access replaces hyphens with underscores (e.g.
`meiva.skills.superpowers.test_driven_development`).

A skill directory structure: root `SKILL.md` (frontmatter must have `name` +
`description`), plus optional sub-directories with their own `SKILL.md` for
deeper detail.

## The load dir

`$MEIVA_HOME/skills/` is the one directory the skill scanner reads. **Every
top-level directory in it loads**; a dot-prefixed directory is a sync's staging
residue and never loads.

- **Add** a skill: copy its directory in. Run `meiva skill scan <dir>` first —
  it prints the supply-chain report and exits 2 on a critical finding (a
  critical finding also keeps the skill out of the tree at scan time).
- **Disable or remove** a skill: move or delete its directory.
- **Edit** a skill: edit its `SKILL.md`; the next invocation reads the new body.
- **Built-in skills** (the ones shipped by the Meiva checkout under
  `meiva_builtins/skills/`) are landed by the skills converge, which only lands a
  missing copy and never overwrites an existing one. `meiva skill update
  [name ...]` replaces the load-dir copy with the checkout's source and reports a
  differing local copy it replaced (a load-dir copy of a built-in is derived
  state — edit the source, not the copy). A subtree that carries a `.preserved`
  marker file survives the replacement.

A skill that lives in a git repo of your own is updated by pulling the repo and
copying the skill directory over the load-dir copy again.

## Notes

- A skill needs a `SKILL.md` at its directory root. Its frontmatter
  (`name` + `description`) is the identity; the directory name must match the
  name (dash and underscore spellings are one name).
- Add skills only from a source you trust: the files run in your own
  environment when an agent follows them.
