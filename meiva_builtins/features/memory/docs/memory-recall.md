# Memory Recall

Memory Recall searches shared memory with the recent conversation and puts the best notes in front of
an Agent's input, so that an Agent does not have to think of calling `meiva.memory.search()`. The
Meta-Harness runs it for every harness. Its trigger, its per-window record and its failure rules are in
[Standing context and Recall](../../../../meiva_meta_harness/docs/agents/harness/recall.md).

It is off by default (`passive_memory_recall_enabled`).

## Search

The Host runs its two-stage `memory-search` pipeline
([Host capabilities](../../../../meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md)):

1. `POST /v1/search_text` embeds the query with `gemini-embedding-2` and returns up to 20 candidate
   notes, without the notes this window was already given and without `MEMORY.md` and `index.md`.
2. `POST /v1/rerank` scores all of them in one `gemini-decision-2` request. The passages this window was
   already given go along as `<already_in_context_memory>`, so a redundant note scores low.

Notes at or above `memory_recall_inject_threshold` (0.70, [calibration](../../../../docs/decisions/agents/context/recall/2026-10-18-passive-recall-threshold.md))
are offered best first, at most `memory_recall_inject_max` (6). Without an index or a reranker, or after
`memory_recall_deadline_seconds` (5.0), there are no hits. There is no fallback to vector order.

## The note

```markdown
Memory notes related to the current conversation, retrieved automatically, each with the passage that matched and its relevance score.
These point into shared memory at meiva.memory.SHARED_PATH -- read a path in full when it looks relevant.

- path/to/note.md (score 0.83): description from frontmatter
  > the passage of the note that matched
```

The description is empty when the note has none; it is never made up from the title or body.

Telemetry: each completed pass logs `event=passive_recall` with `search_ms` and `injected`.

## See also

- [meiva.memory](memory-api.md): searching on demand
- [Memory-Indexer](../../../../meiva_meta_harness/docs/services/gateway_side/memory_indexer/memory-indexer.md): the vector index
