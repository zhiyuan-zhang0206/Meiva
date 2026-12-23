# consolidation skill — Daily Consolidation

## What it is

`meiva_builtins/features/memory/skills/consolidation/SKILL.md` (loaded name `meiva.skills.meiva_memory.consolidation`, a sub-skill of [meiva_memory root skill](../README.md)): the consolidation process for the shared memory notes (`meiva.memory.SHARED_PATH`, inside the Vault git repo). During the day agents write notes into the working tree; on trigger they are merged to keep the pool committed / pushed / searchable. git / gh operations are all wrapped in the `meiva memory` CLI — the agent only runs one command per step.

## Role naming (2026-08-01)

- **Memory Arbiter** = the cluster-level administrator agent (the old "Memory Steward" name). It runs the arbiter flow: merge all machine PRs, resolve conflicts, curate.
- CLI verb names are unchanged: `arbiter` == the Arbiter's command.
- Moving each machine's notes to `main` is not an agent role: the hourly `memory-sync`
  [schedule](../../../../../schedules/README.md) does it.

## Triggers

1. **Daily 04:00** scheduled full Meiva Dream consolidation (Arbiter, woken by the host's `memory-arbiter` node schedule) and **07:00** health check.
2. A user or agent asks the Arbiter to consolidate.

## Four-Phase Meiva Dream Workflow

Each full consolidation runs four phases inside an isolated git worktree (`git -C ~/.meiva/vault worktree add -q -B <branch> $W origin/main`; consolidation work never commits on the shared checkouts' branches; the pool pre-commit hook enforces size caps and validation, not branch choice):
1. **Phase 1 (Orientation)**: Scan `MEMORY.md` and directory `index.md` files to map topic layout and size budgets.
2. **Phase 2 (Gather Signal)**: Run `skills/consolidation/scripts/dream_gather.py` to intersect optional note body file links against repository file trees and recent git commits, flag expired `stale_after` and aging `verified` dates, and identify pool churn/conflict hotspots; collect three incremental signals — (a) recent session transcripts (`USER_INPUT` corrections and rulings), (b) generalized World Truth Probes (multi-repo paths/symbols/contracts, cluster DB agent roles and recent activity and schedule states, host environment and `<!-- fact-check: ... -->`), and (c) per-agent `workspaces/*/memory/` notes.
3. **Phase 3 (Consolidation)**: Enforce one dateless canonical file per rule/topic slot, overwrite canonical state in place when rulings or world truth change, `git rm` superseded/expired date-suffixed fragments, populate/refresh Dream OKF provenance and lifecycle fields (`description`, `verified`, `stale_after`) on canonical notes, and convert relative time words to explicit `YYYY-MM-DD` dates.
4. **Phase 4 (Prune & Index)**: Keep `MEMORY.md` conflict-free and concise, run `rebuild_memory_index.py` + `validate.py`, land via PR, clean up the temporary worktree.

## Three Deployment Topologies

- **Single box** (default): sole consolidator; a remote-backed checkout stays on `sync/<machine>`, a local-only one on its own branch.
  Remote-backed pools use `scripts/consolidate.py`. A local-only pool has no
  remote and uses a local git commit; the
  wrapper unconditionally pushes and has no local-only mode.
  A daily schedule is created only for authorized ongoing maintenance.
- **Arbiter / arbiter** (multi-host, one resident machine — the Memory Arbiter agent): holds the schedule; `skills/scripts/arbiter_merge.py` squash-merges ready review PRs (never `sync/*`), and the Arbiter re-curates `MEMORY.md` (16000 character cap ≈ 200 lines index (Claude Code auto-memory scale), enforced by pre-commit hook).

## Content Discipline

The entrypoint keeps common content and index constraints, then selects
`references/single-box.md` or `references/arbiter.md`
using the deployment and assigned role. Loading the skill does not assign a
multi-host role; keep-local consolidation stays local.

Topic directories are shared, `machines/<name>/` holds per-machine notes; `MEMORY.md` is a curated index injected into all agents each session. Large content (handoff / logs / binaries) does not go into the pool; move to Vault and leave pointer notes.

## Key Dependencies

- [Meiva Memory Skills](../README.md) — shared-memory entrypoint and assigned-role references
- [meiva.memory — Long-term Memory Pool (Feature Provided)](../../docs/memory-api.md) — the `meiva.memory` pool itself being operated on
- [Memory Indexer](../../../../../meiva_meta_harness/docs/services/gateway_side/memory_indexer/memory_indexer.md) — the patrol that re-embeds the changed notes
