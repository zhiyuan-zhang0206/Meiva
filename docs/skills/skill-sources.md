# Skill sources

A Meiva Harness agent's skill tree has three sources, mounted in this order
(`meiva/support/packages/skills/skill_tree.py:scan_tree`):

1. **Built-in skills, from the code tree.** `builtin_skill_dirs` lists
   `<repo>/meiva_builtins/skills/<group>/<name>/` and
   `<repo>/meiva_builtins/features/<f>/skills/` (a feature's skills folder is
   itself one skill, as `memory` is, or holds one skill per child folder, as
   `fleet` does). Each folder mounts at the tree root under the name its own
   SKILL.md declares; its nested skills travel with it
   (`meiva.skills.meiva_memory.consolidation`). The repo is the running code's
   own (`base.paths.repo_root()`), so a deploy changes the built-ins with the
   code. Nothing is copied into the home.
2. **User skills, `$MEIVA_HOME/skills/`.** Skills you add. Every top-level
   directory loads except a dot-prefixed one; there is no install registry and
   no enabled flag. Run `meiva skill scan <dir>` first for third-party content.
3. **Provider roots.** Project-local skill folders a feature contributes (the
   `meiva_code` feature's `.claude/skills`, `.agents/skills`, `.meiva/skills`
   of the working repo); see [Project-local skills](project-local.md).

## Name collisions

Built-ins and user skills are one mount layer. A user skill that takes a
built-in's name (dash and underscore fold together) is skipped with a warning that
names both folders: a built-in has one source, and a stale copy must never shadow
it. Of two user skills with one name, the first in folder order loads. A
byte-identical SKILL.md is deduplicated rather than refused. Provider roots are
later layers and override a same-named built-in or user skill.

A home that predates this layout carries copies of the built-ins in
`$MEIVA_HOME/skills/` (`gmail`, `meiva-guide`, `meiva_fleet`, `meiva_memory`,
...). Delete them; the user's own skills stay.

**Not a source — the real `.agents/skills/` project skills.** The
repo-development workflow and Meiva-cluster-operations family (review-contribution,
meiva-self-development, ...) are not fleet-distributed (see
`docs/decisions/runtime/processes/shutdown/2026-08-20-stop-fleet-distributing-kernel-contributor-skills.md`).
They reach agents only through the project-local mount.

External harness homes are outside this contract. The Agent Host converges the
same built-in skills (`builtin_skill_dirs`) into the Claude Code, Codex and
Antigravity skill directories itself. See
[External harness skills](external-agent-user-bridge.md).
