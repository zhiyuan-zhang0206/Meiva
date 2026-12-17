# Skill sources (load-directory sync)

One load directory: `~/.meiva/skills/`. Every top-level directory in it loads,
except dot-prefixed staging residue (`.<name>.new`, `.<name>.trash`). There is
no install registry and no enabled flag.

Converge (`cli/commands/extensions/skills_sync.py`, `converge_skills`) lands two
source types into it, bootstrap-only (a missing copy is landed; an existing copy
is never touched, and a copy whose source vanished is not removed):

1. **Repo built-in**: `<repo>/meiva_builtins/skills/` → `~/.meiva/skills/<name>/`.
2. **Built-in feature skills**: `<repo>/meiva_builtins/features/<f>/skills/` →
   `~/.meiva/skills/<feature id>/`.

`meiva skill update` replaces a differing copy (reported; local copies are
derived state) and lands missing ones. Subtrees holding a `.preserved` marker
survive replacement. Hand-placed skill directories simply load; run
`meiva skill scan <dir>` to apply the supply-chain scan first.

**Not converged — the real `.agents/skills/` project skills.** The
repo-development workflow and Meiva-cluster-operations family (review-contribution,
meiva-self-development, ...) are not fleet-distributed (issue #146;
`docs/decisions/runtime/processes/shutdown/2026-08-20-stop-fleet-distributing-kernel-contributor-skills.md`).
They reach agents only through the project-local mount; see
[Project-local skills](project-local.md).

The external-agent operator bridge is outside this load-directory contract. A
host-global converge step (`cli/commands/extensions/external_skills.py`)
projects the complete `meiva-guide` package into an already-present Codex or
Claude Code home. See
[External-agent operator skill bridge](external-agent-operator-bridge.md).

General methodology and user-service skills (`meiva-serious-engineering`,
`meiva-serious-research`, `meiva-corp`) are repo built-ins, so the first source
lands them in the load directory. Their `.agents/skills/` entries are
open-standard symlink mirrors, not project-skill sources.
