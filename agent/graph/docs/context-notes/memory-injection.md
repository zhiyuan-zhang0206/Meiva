# Memory Injection — The Three Memory Notes

## Responsibility

`meiva_memory` owns every memory context note; disabling the feature removes the
stores, the SDK surface, the notes, and the write-discipline section together
(`notes.py` builds the two index notes —
[Memory index notes — the two stores' standing context notes](../../../../meiva_builtins/features/memory/docs/memory-index-notes.md) — `inheritance/inherit.py` the
inherited one —
[Memory inheritance — INHERIT.md read off the birth chain](../../../../meiva_builtins/features/memory/docs/memory-inheritance.md) — and `agent_runtime.py`
registers all three, the `memory_discipline_section` prompt section, and the recall
hook. The `meiva.memory` SDK surface is `meiva/memory.py`.

The built-in harness puts the discipline in its system prompt and the registered
notes right after it. The Host-managed built-in graph installs the memory feature's
standing contributions in Meiva Harness window initialization. External harnesses get
the same ranked feature notes and portable discipline through the input composer.
They receive standing context on a new provider session and after provider
context compaction. On resume the provider record determines whether a
post-compaction delivery is still due. See
[Standing Context](context-notes.md) for the registry and
[MMH input composition](../../../../base/agents/docs/harness/harness.md#mmh-input-composition)
for delivery.

## The notes

- **Shared MEMORY.md** (rank 20; shared memory root `meiva.memory.SHARED_PATH`, pointer
  index, visible to all agents) — the `memory_index_inject_enabled` agent setting (`AgentSlices`).
  Not `on_fork` (cluster-wide; grafting duplicated it — issue #1320).
- **Personal memory** (rank 40; `meiva.memory.PERSONAL_PATH`, the workspace's `memory/`
  folder: its `MEMORY.md` index, entries as sibling files read on demand) —
  `memory_per_agent_inject_enabled` on the agent slices, `on_fork`. Empty index
  created if missing. **Only the index is injected**; past
  `memory_per_agent_index_max_lines` (default 200, 0=off) a maintenance
  reminder is appended — no truncation.
- **Inherited memory** (rank 45; `inheritance/inherit.py`): the `INHERIT.md`
  files in the personal memory folders of an agent's ancestors (pure Markdown in their workspaces), read at every
  window establishment from the first `memory_inherit_depth` hops (default 1,
  0..10, 0=off) up the immutable birth chain (`agents_meta.born_spawner`;
  on a fork the chain is the fork source's). Chain read: one light gateway call
  (`GET /api/agents/{id}/born-chain`, no tie graph), cached per process — the
  chain is immutable; a failed read yields no note and retries at the next
  establishment. MMH reads its existing Host birth-chain service and resolves
  local ancestors to their registered workspaces. Content is read from this
  machine's workspaces, so only
  ancestors that ran here contribute — a remote ancestor is skipped and named
  in a footer (same-machine read, v1). Size guardrails
  (`memory_inherit_max_block_chars` / `memory_inherit_max_total_chars`, 0=off)
  truncate oversized declarations with a visible marker plus a warning — never
  silently. Content carries no timestamps, so unchanged state is byte-stable.
  `on_fork`: the inherited note carries the SOURCE's chain, so `_handle_fork`
  grafts the new agent's own after the fork marker (the inherited copy stays in
  the source's history — see [[agent/graph/docs/context-notes/context-notes.md|Standing
  Context]]).

`inherited_blocks.extract_inherit_body` normalizes CRLF, strips an optional
leading YAML frontmatter block with `_frontmatter_body`, and trims whitespace.

## Write discipline

`agent_runtime.py:memory_discipline_section` supplies fixed system-prompt text
for three layers: shared memory at `meiva.memory.SHARED_PATH`, personal state in
`MEMORY.md` and `<slug>.md` under `meiva.memory.PERSONAL_PATH`, and descendant context in
`INHERIT.md` there. All agent-facing text names these by constant or absolute path, never as a
relative `memory/...`. Shared notes hold reusable rules, broadly useful facts and
user rulings; personal notes may retain verbose working state.

Two-Stage OKF keeps writing simple: agents write pure Markdown (`# Title`, a
high-level description paragraph, then the body), without write-time frontmatter
or `type/*` tags. Provenance uses inline body Markdown file links. Meiva Dream
adds canonical OKF description and lifecycle fields during consolidation.

The discipline weighs self-verifying sources (code, cluster state, filesystem),
asserted sources (maintained project instructions and docs), and remembered
claims. Check current evidence and timestamps when they disagree; repo facts
carry a path, command or SHA verification point. Search before writing, update
canonical notes in place, and correct stale claims in the same turn they are
noticed, before continuing the task.
