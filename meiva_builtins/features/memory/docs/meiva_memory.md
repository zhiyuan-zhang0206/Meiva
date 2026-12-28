# meiva_memory — Memory Pool

## What it is

`meiva_memory` is the shared memory pool: the `meiva.memory.*` SDK surface, the pool's template and
validator, and the memory skills. What an Agent is told about its memory comes from the Multi-Harness Runtime on
every harness: the shared and personal indexes, [inherited memory](memory-inheritance.md), the rules for
writing notes, and [Memory Recall](memory-recall.md)
([Standing context and Recall](../../../../meiva_meta_harness/docs/agents/harness/recall.md)).

There is no write-time hook: `meiva.files` stores a note exactly as written, and the pool's rules are checked by the validator at commit and Dream time ([Memory Pool Scaffold and Validator](memory-pool-scaffold.md)).

The memory skills are `meiva.skills.meiva_memory`
(Two-Stage OKF: pure-Markdown notes at write time, enrichment during Dream) and
`meiva.skills.meiva_memory.consolidation` (four-phase **Meiva Dream**: orientation,
gather signal, consolidate, prune and index). `dream_gather.py` gathers workspace
candidates across hosts and tracks content hashes in
`sources/dream/workspace-memory-ledger.json`; `scope_trapped_candidates` is a P0
promotion signal. After promotion, private notes are pruned to canonical pointers.

**Host-side scaffolding and validator**: explicit `meiva memory init` brings up this cluster's memory pool checkouts and lays the feature's `template/` down inside the authoring one (the `memory/MEMORY.md` index and the pre-commit character-cap guard); the pool's own `validate.py` runs on every commit. Idempotent, non-destructive, and service startup never touches the memory repository: [Memory Pool Scaffold and Validator](memory-pool-scaffold.md).
Skill nodes see [Meiva Memory Skills](../skills/README.md).

## Provided SDK surface

The `meiva.memory` namespace is the framework module `meiva/memory.py`; it loads in every process, including exec children.

- `meiva.memory.SHARED_PATH` — shared memory root path (`$MEIVA_HOME/vault/memory`, from the bound context's Meiva home each time it is read, so reading it outside a bound context raises), read by all agents
- `meiva.memory.search(query, k=5)` — semantic search, returns `list[MemoryMatch]` (`path`, `description`, `tags`, `score`, `chunk`), most relevant first
  (description empty string when absent; tags are empty or come from optional frontmatter tags)
- `meiva.memory.PERSONAL_PATH` — the agent's personal memory folder (`<workspace>/memory`), resolved from the SDK identity when read; maintained by that agent alone

There is no writer: an agent writes notes with `meiva.files.write` (see [Memory API](memory-api.md)).

## Key dependencies

- [Memory-Indexer — Memory Pool Vector Index](../../../../meiva_meta_harness/docs/services/gateway_side/memory_indexer/memory-indexer.md) — background indexing service
- [Language Model Provider Layer](../../../../meiva_harness/docs/lm/lm/lm.md) — semantic search uses LLM embeddings

## Configuration

- Host `indexer_enabled` in `meiva/support/packages/memory_config.py:MemoryConfig` defaults to true independently
  of `MEIVA_MEMORY_INDEX_INJECT`: disabling prompt injection leaves search available.
  Set it false in
  `$MEIVA_HOME/configs/meiva_memory/config.json`, then use normal stop/start to disable
  indexing. Agent overlays cannot change it. Read-only roster/status evaluation
  uses defaults for an absent image without writing; invalid existing data fails the read
  (`read_memory_config`) and skips the service. The image is sealed at service birth.
- Optional `lfs_enabled` (false) and `lfs_url` (empty) configure Git LFS at the
  Vault root when both enabled and given a nonblank URL; see
  [Vault and optional Git LFS](memory-pool-scaffold.md#vault-and-optional-git-lfs).
- Pool path: `$MEIVA_HOME/vault/memory`, resolved per access; no `MEIVA_MEMORY_POOL` variable.
- `passive_memory_recall_enabled` on the agent slices: passive recall feature toggle (default in [Memory Recall — Passive Memory Recall](memory-recall.md))
- `memory_inherit_depth` on the agent slices: ancestor hops a descendant inherits `memory/INHERIT.md` from (per-agent, default 1; 0 disables). Size guardrails: `memory_inherit_max_block_chars` / `memory_inherit_max_total_chars` (0 disables one)

## Notes

- Memory notes are shared cross-agent — a note written by one agent can be searched by another
