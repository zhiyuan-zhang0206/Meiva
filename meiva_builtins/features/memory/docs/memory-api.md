# meiva.memory — Long-term Memory Pool

## Attribution

**Provided by the `meiva_memory` feature** (module `meiva/memory.py`, loaded in every process).

## What it is

A shared markdown note folder (`~/.meiva/vault/memory`), used by all agents. Notes are discovered via semantic search and synced across machines by the hourly [`memory-sync` schedule](../../../../schedules/README.md) on each host that enables it; a note takes about two hours to reach another machine.

Two types of memory, each serving different audiences:
- **Shared memory** (`meiva.memory.SHARED_PATH`): notes visible to all agents. Write durable facts that other agents need when taking over your role — user preferences, hard constraints, long-term decisions.
- **Personal memory** (`meiva.memory.PERSONAL_PATH`, the workspace's `memory/` folder on disk): your own durable state, maintained by yourself (the agent keeps its `MEMORY.md` index by hand), surviving across compactions.

### Descendant inheritance (personal store → descendants)

An agent hands standing guidance to the descendants it spawns by writing pure Markdown in `INHERIT.md` in its personal memory folder; there are no fences or special tags. Only `INHERIT.md` is injected; detail files the agent keeps under `inherit/<slug>.md` are read on demand by descendants.

- `INHERIT.md` in the personal memory folder is read at every context-window establishment (cold start / post-compact) for the first `memory_inherit_depth` (default 1, 0=off, ≤10) hops up the ancestor chain (the effective parent at each hop), nearest ancestor first.
- Only ancestors that ran on the same machine contribute; a remote ancestor is skipped and named in the note's footer.
- Size guardrails: `memory_inherit_max_block_chars` (4000) / `memory_inherit_max_total_chars` (16000) — over either, the note carries a visible `[truncated …]` marker and the log a warning; 0 disables one.
- Content is a pure function of (chain, files, settings) — no timestamps — so unchanged state re-renders byte-identical.

## Core API

- `SHARED_PATH: PosixPath` — shared memory root directory `~/.meiva/vault/memory`
- `PERSONAL_PATH: PosixPath` — the agent's own memory folder, `<workspace>/memory`, resolved from the current SDK identity (an attached external lease first, then the process identity) when read; raises when no identity is bound
- `search(query, k=5, *, timeout=None) → list[MemoryMatch]` — searches the shared pool; returns up to `k` (at most 100) `MemoryMatch(path, description, tags, score, chunk)` named tuples, most relevant first. `path` is absolute, `chunk` is the passage that matched, and `score` ranks the passage against the query: the embedding similarity when the memory index answers, a term-match score when the host falls back to scanning notes. Every match is returned whatever its score; the caller decides what a weak match deserves. `timeout` bounds the search in seconds (at most 15) and travels in the request as its deadline. Without a host SDK connection (a process the host did not launch) it raises `RuntimeError`; a host that cannot answer raises `HostSDKError`
- `MemoryMatch` — the result tuple above, exported in `__all_for_meiva__` so `help(meiva.memory)` renders its fields

The search runs on the host that launched the agent: the SDK sends one `SearchMemory`
request over the host SDK socket, and the host's capability service answers it (see
[Host capabilities](../../../../meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md)).
An agent's search tries the memory-search sidecar's semantic index first (the query is
embedded with Gemini Embedding 2 (`gemini-embedding-2`)), then the sidecar's text search, then a
scan of the pool's Markdown files. Each hit carries a pool-relative `path`, the note's
frontmatter `description` and `tags`, the `score` and the matched passage; the SDK resolves
the path against the runner's memory root.

Personal-index injection and `PERSONAL_PATH` resolve the current SDK identity:
an attached external lease takes precedence over a hosted turn, then the process
identity. External lease validity is checked before reading or creating memory
files. A note written with `meiva.files` takes effect on the filesystem immediately;
it is not a feature state journal entry and does not wait for any handoff.

## Writing a note

Write free-form Markdown notes with `meiva.files.write`, `meiva.files.append` or
`meiva.files.edit` under `SHARED_PATH` or `PERSONAL_PATH`. Dream consolidation
handles shared-note organization and metadata. See [Memory Pool Scaffold and
Validator](memory-pool-scaffold.md) for the consolidated pool's checks.

## Key Dependencies

- [meiva_memory — Memory Pool](meiva_memory.md) — the owning feature
- [Memory-Indexer — Memory Pool Vector Index](../../../../meiva_meta_harness/docs/services/gateway_side/memory_indexer/memory-indexer.md) — vector index service
- [Memory Search — NumPy exact-search service](../../../../meiva_meta_harness/docs/services/gateway_side/memory_search/memory-search.md) — the vector store service
- [Host capabilities](../../../../meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md) — the host side of `search`
- [Memory Recall — Passive Memory Recall](memory-recall.md) — passive recall mechanism (provided by the same feature)
- [Memory Pool Scaffold and Validator](memory-pool-scaffold.md) — the rules a written note is checked against at commit time
