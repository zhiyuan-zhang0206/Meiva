# Project-local skills

Beyond the built-in skills and the `~/.meiva/skills/` user skills ([Skill sources](skill-sources.md)), **project-local skills** mount at scan time via provider roots (`skill_sources` declared by the `meiva_code` feature's SDK surface): the working repo's `.claude/skills` (Claude Code compatibility), `.agents/skills` (the open Agent Skills standard directory) and `.meiva/skills` (Meiva-native, scanned last so it wins), resolved from `meiva.cwd` — see `base/packages/skills/project_roots.py:project_skill_roots`.

The standard directory is the open surface: a repo keeps its skills under `.agents/skills/` and links `.meiva/skills` / `.claude/skills` back to it, so Meiva, Claude Code and any Agent-Skills-standard client load the same set. The same content reached through several paths is deduped by content hash (`meiva/skills/__init__.py:_scan_tree`).

For Meiva's own repo, this mount is the **only** distribution path for the
real repo-development workflow and Meiva-cluster-operations skills since
2026-08-21 (issue #146): `.agents/skills/` is not a built-in skill source,
so those skills load exactly when the agent works inside the
checkout (`meiva.cwd` under the repo) and never reach Meiva's fleet-wide
runtime skills. Separately, the Agent Host copies the built-in skills into the skill
directories of the external harnesses it runs. That copy goes to external clients
and is not a Meiva runtime skill source. See
[External harness skills](external-agent-operator-bridge.md).
The four general skills mirrored alongside them — `meiva-serious-engineering`,
`meiva-serious-research`, and `meiva-corp` — are instead built-ins loaded from `meiva_builtins/skills/`;
the mirror preserves the open-standard path while content-hash dedup keeps the
same skill from loading twice in a checkout.

Contributor entry: [docs/contributing.md](../../docs/contributing.md).
The repo-specific `review-contribution` skill routes a contributor self-check to
current convention and component owners; it does not require a reviewer agent.

## Key Dependencies
- [Skill System](skills.md) — the mount/scan machinery this node extends
- `meiva_builtins/features/code/_walk.py` — `project_skill_roots`, the three candidate paths
