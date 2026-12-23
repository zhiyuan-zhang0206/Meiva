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

`$MEIVA_HOME/skills/` holds the skills you add. **Every top-level directory in
it loads**; a dot-prefixed directory never loads.

- **Add** a skill: copy its directory in. Run `meiva skill scan <dir>` first —
  it prints the supply-chain report and exits 2 on a critical finding (a
  critical finding also keeps the skill out of the tree at scan time).
- **Disable or remove** a skill: move or delete its directory.
- **Edit** a skill: edit its `SKILL.md`; the next invocation reads the new body.
- **Built-in skills** (`meiva_builtins/skills/` and the feature skills) load
  straight from the running release's code tree; nothing is copied into the
  load dir. Change one in the code tree (L4). A directory in the load dir that
  takes a built-in's name is refused: every skill scan fails with
  `SkillNameCollision` naming both folders until you rename or delete the copy.

A skill that lives in a git repo of your own is updated by pulling the repo and
copying the skill directory over the load-dir copy again.

## Notes

- A skill needs a `SKILL.md` at its directory root. Its frontmatter
  (`name` + `description`) is the identity; the directory name must match the
  name (dash and underscore spellings are one name).
- Add skills only from a source you trust: the files run in your own
  environment when an agent follows them.
