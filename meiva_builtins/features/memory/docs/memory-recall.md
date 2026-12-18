# Memory Recall — Passive Memory Recall

## What it is

**Passive Memory Recall** is a mechanism in the agent graph's `claim` stage: when new inbound messages wake the agent, the system automatically performs a semantic search over the last 6 dialogue messages, asks the host that launched the agent to search the shared memory pool's semantic index (embedding similarity of the best-matching chunks), and injects the notes scoring at or above a threshold — at most 6 — as a system annotation into the agent's context.

The agent **does not need to actively call `meiva.memory.search()`**—relevant memories surface automatically. Each injected note presents path, score, frontmatter description and the passage that matched — `meiva.memory.search`'s fields minus tags (the injected note is a pointer, not a tag list). Description is empty when absent, never synthesized from title/body.

## Difference from Memory Injection

| Mechanism | Trigger | Injected content | Quantity |
|---|---|---|---|
| **Memory Injection** (`notes.py`, laid down by the `init_context` node) | Whenever the context window is established (cold start / after compaction) | MEMORY.md index (shared pool + per-agent) | Fixed (full index text) |
| **Memory Recall** (`memory_recall.py`) | Every new inbound message (user / agent / schedule / system — watcher & shell wake-ups skipped) | Memory pool notes whose relevance score reaches the threshold, with the matched passage | Score ≥ `memory_recall_inject_threshold` (0.40) → inject ≤ `memory_recall_inject_max` (6), or none |

The two are complementary: injection gives the agent a "memory directory", while recall pushes relevant content automatically during conversation.

## Mechanism Details

- **Trigger condition**: `passive_memory_recall_enabled` (default **on**; a cluster opts out by pinning `MEIVA_PASSIVE_MEMORY_RECALL=false` in its `.env` — `cluster-pinned` scope, so it applies cluster-wide), and memory index available. This node owns the recall settings' documented defaults; the authority they track is `base/config/domains/agent/settings.py`
- **Query construction**: Takes the last 6 "real dialogue" messages (agent replies + inbound chats), excludes system heartbeats/lifecycle markers/previous recall injections (`meiva/input_composer/recall/conversation_query.py:build_conversation_query`, shared with skill recall, [Skill Recall — Offering the Skills That Fit the Request](../../../../agent/graph/docs/skill-recall.md))
- **Trigger gate**: fires on inbound from a real source — user chat, a peer agent (`agent:`), a scheduled turn (`schedule:`), or a system notice — and skips shell wake-ups and historical watcher messages (`shell:` / `watcher:`; `tail_has_recallable_inbound` in `agent/messages/tail.py`)
- **Search**: one `SearchMemory(purpose="recall")` request over the host SDK socket, answered by the host's capability service (see [Host capabilities](../../../../services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md)). A recall search is answered from the memory-search sidecar's semantic index only — the query is embedded with the indexer's EmbeddingGemma model and the sidecar returns the nearest chunks — so the threshold always compares similarity scores; with no semantic index configured the host answers no hits. Unlike an agent's `meiva.memory.search`, there is no text-search or file-scan fallback. Recall holds no model call and no relevance judgement of its own. It asks for exactly `memory_recall_inject_max` results and sends the context window's already-injected paths as the request's `exclude` list, so the host drops them before counting results: they take no result slot. The request carries `memory_recall_deadline_seconds` as its deadline, so the host stops searching when the pass gives up. `memory_recall_inject_max` is at most 100 (the search's result limit), and a context window that has had more than 800 distinct notes injected (the `exclude` limit) gets no further recall: the request is out of bounds, which logs at error. The record is per window: a compaction summarizes the injected notes away, so the next pass starts from an empty record and may recall the same notes again (see `MemoryState.window` in [Agent State](../../../../agent/docs/state.md))
- **Threshold**: injects the results scoring at least `memory_recall_inject_threshold` (default 0.40, lowered from 0.72 on 2026-11-29 under recall-first policy alongside recall-first wording in `rerank.py` and live-verified on `liquid-d1.2-ultra`; prior high-precision calibration at 0.72 is recorded in [decision](../../../../docs/decisions/agents/context/2026-10-18-passive-recall-threshold.md)), best first, at most `memory_recall_inject_max` (6). A turn where nothing reaches the threshold injects nothing. That calibration was made against the gateway's decision-model probability; the host answers recall with embedding similarity, whose scale differs, so the threshold awaits recalibration against it
- **Dedup**: Done by the search, not after it: notes already injected in this context window are excluded before ranking, so the cap fills with the next-best candidates. If every candidate is already injected, nothing is
- **Degradation**: Any failed search skips the turn instead of failing it — the hook runs inside `before_llm`, so an escaping exception ends the agent process rather than the recall. A process the host did not launch has no host connection and does not search. A host that refuses or cannot be reached (`HostSDKError`) logs at debug, because that state clears itself; a request out of the host's bounds logs at error under `event=passive_recall`, because nobody designed for it. The whole pass runs under `memory_recall_deadline_seconds` (default 5.0): on expiry the turn proceeds with no recall (logged under `event=passive_recall`) and the next inbound turn retries

## Injection Format

```markdown
Memory notes related to the current conversation, retrieved automatically, each with the passage that matched and its relevance score.
These point into shared memory at meiva.memory.SHARED_PATH -- read a path in full when it looks relevant.

- path/to/note.md (score 0.83): description from frontmatter
  > the passage of the note that matched
```

Telemetry: each completed pass logs `event=passive_recall` with `search_ms` and `injected`; the `meiva_memory` Grafana panels (runs, empty ratio, search latency, notes injected, deadline skips) read those.

## Key Dependencies

- [meiva.memory — Long-term Memory Pool (Feature Provided)](memory-api.md) — Memory pool SDK
- [Memory-Indexer — Memory Pool Vector Index](../../../../services/docs/gateway_side/memory_indexer/memory-indexer.md) — Vector index service
- [Language Model Provider Layer](../../../../base/lm/docs/lm/lm.md) — Embedding model for semantic search
- [Standing Context — What Sits Behind the System Prompt](../../../../agent/graph/docs/context-notes/context-notes.md) — the standing head recall notes are injected beside
- [Context Window — Context Management](../../../../agent/graph/docs/context-window/context-window.md) — injection is constrained by context window capacity
