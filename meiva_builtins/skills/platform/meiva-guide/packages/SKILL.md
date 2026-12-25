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

`$MEIVA_HOME/skills/` holds every skill: the built-in ones, which the Host copies
there when it starts, and the ones you add. **Every top-level directory in it
loads**; a dot-prefixed directory never loads. `.meiva-skills.json` in it names the
built-in folders; every other folder is yours, and the Host never changes it.

- **Add** a skill: copy its directory in. Run `meiva skill scan <dir>` first —
  it prints the supply-chain report and exits 2 on a critical finding (a
  critical finding also keeps the skill out of the tree at scan time).
- **Disable or remove** a skill you added: move or delete its directory.
- **Edit** a skill you added: edit its `SKILL.md`; the next invocation reads the new body.
- **Do not edit or delete a built-in skill here.** Each Host start makes the
  built-in folders match the running release: a deleted one comes back, and an
  edited one is replaced after the edited copy is saved to
  `$MEIVA_HOME/backups/skills/<name>-<time>/`. Change a built-in in the code tree
  (L4), or copy it to a new name and edit the copy (its `name` must match).
- **Do not reuse a built-in's name.** A folder of yours with exactly that name
  loads instead of the built-in, and each Host start logs a warning. One that
  differs only in dashes and underscores is skipped, and each scan logs a warning.

A skill that lives in a git repo of your own is updated by pulling the repo and
copying the skill directory over the load-dir copy again.

## Per-agent skills

An agent can also keep private skills under `<workspace>/skills/<name>/SKILL.md`,
using the same directory layout as `$MEIVA_HOME/skills/`.

- **Scope:** visible only to that agent (other agents do not load it).
- **Precedence:** loaded after `$MEIVA_HOME/skills/`; when a skill in
  `<workspace>/skills/` shares the same name as a global skill, the workspace
  copy overrides it (last-wins). A missing `<workspace>/skills/` directory is
  ignored without error.
- **Child workers:** spawned workers get their own workspace and do not
  automatically inherit the parent agent's `<workspace>/skills/`.
- **Scanning:** run `meiva skill scan <workspace>/skills/<name>` before relying
  on third-party content.

## Notes

- A skill needs a `SKILL.md` at its directory root. Its frontmatter
  (`name` + `description`) is the identity; the directory name must match the
  name (dash and underscore spellings are one name).
- Add skills only from a source you trust: the files run in your own
  environment when an agent follows them.
