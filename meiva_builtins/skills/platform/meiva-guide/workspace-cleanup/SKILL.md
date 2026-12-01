---
name: workspace-cleanup
description: "Reclaims inactive Meiva agents' workspaces while preserving recoverable state. Use for disk pressure or planned workspace cleanup."
---

# Meiva Ops — Workspace Cold-Data Disposal

## Zero-loss principle

The core principle (user ruling 2026-08-25): **preserve all information — no
data loss, ever.** The memory system is not mature enough yet; anything
deleted may be unrecoverable. Disposal is classification-and-preservation,
not deletion:

- **Duplicate PDFs** — organize shared PDFs and store them in one place on
  Google Drive.
- **Public repo clones** — convert to shallow clones, or delete the local
  copy keeping only the URL.
- **Hardware fallback** — when disk is still insufficient after the above,
  buy a larger-storage Mac mini (pre-approved by the user) instead of
  over-optimizing deletions.

Periodically run a dynamic workflow to sweep workspaces: classify how much
content belongs in the Vault and how much belongs in memory (apply the shared
memory-vault rule).

## Trigger & Ownership

Run disposal when the disk watermark exceeds 85% or during the monthly
inspection. Hook it into the existing schedule system: fold it into the routine
sweep or use a separate cron. The default executor is #312 or #1818.

A workspace qualifies for cold storage when its agent is idle and both
conditions hold:

- `last_active` is more than 30 days ago.
- All tasks owned by the agent are `closed`.

The executor handles cleanup. Look up the agent with
`meiva.agents.list_agents(query=str(agent_id))` and read its row's `spawner`.
If the spawner is `agent:<id>`, look up that agent by ID to check responsibility.
Follow the recorded agent spawners by ID to find the responsible ancestor.
If an ancestor is responsible for the work, hand over the
workspace with a **7-day deadline**. If no action occurs within that deadline,
the executor disposes of the workspace as usual, writes the tombstone, and
notifies the ancestor. This prevents a handover from becoming permanent
shelving.

If no ancestor owns the work, #312 or #1818 disposes of the workspace.

The agent keeps its identity and conversation when its workspace is archived.
If work resumes, recover needed files using the tombstone.

## Disposal criteria

Apply these quantified criteria without on-the-spot judgment:

- Delete regenerable content such as `.venv`, `node_modules`, caches, and logs
  directly. Do not archive it.
- Archive everything else to Drive under `My Drive/meiva-cold-*/` as an
  online-only placeholder.

## Tombstone & ledger

- Write the tombstone at the parent level:
  `~/.meiva/workspaces/<id>.TOMBSTONE.md`. Include the time, reason, destination,
  and recovery procedure. Never put it inside the directory being moved; it
  would disappear with that directory.
- Keep the ledger at a fixed location: one shared-memory index entry and one
  record per disposed directory. Each record carries the sha256 manifest path.
- Use the ledger as the **archive exemption list**. Register archived
  directories as exempt and exclude them from whole-tree backup, indexer, and
  disk scans so one full scan cannot rehydrate the whole disk.
- Store the sha256 manifest twice: locally and at a non-placeholder Drive path.

## Red lines

- Never touch the workspace of a resident role or an agent with an in-flight
  task.
- If the workspace contains user deliverables, including reports or links the
  user has used, notify #405 before disposing of it.
