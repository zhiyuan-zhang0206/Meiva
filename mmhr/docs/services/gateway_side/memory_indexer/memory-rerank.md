# Memory Search Read Path (Two-Stage `gemini-embedding-2` + `gemini-decision-2`)

Memory search and passive recall use a two-stage pipeline served by the shared
`memory-search` sidecar (keeping `GEMINI_API_KEY` centralized on `memory-search`
while clients verify freshness against their local Vault).

## Current Read Path

- **Stage 1 — `POST /v1/search_text` (`gemini-embedding-2`)**: embeds the query
  and retrieves fresh unique candidate documents (excluding `exclude` paths and
  `EXCLUDED_MEMORY_BASENAMES = ("MEMORY.md", "index.md")` before top-k
  selection).
- **Cross-host freshness**: every row stores a vault-relative POSIX path and a
  SHA-256 `content_hash` of the note text. Clients over-fetch (`max(20, k) * 2`,
  bounded by 1000), drop missing/escaping/hash-mismatched hits, and refill from
  the remaining candidates.
- **Stage 2 — `POST /v1/rerank` (`gemini-decision-2`)**: sends up to 20 fresh
  unique candidate documents in one Google Decisions request (`POST
  /v1beta/decisions`) with shared scoring rules once in the `input` header,
  `<conversation_query>`, optional `<already_in_context_memory>` (only when
  prior-turn passive-recall `<memory_block>` entries are present — never
  `MEMORY.md`), and `<candidate_memory_documents>`. Returns hits sorted by
  Decision 2 probability descending (tie-broken by raw cosine descending),
  reporting the probability as `score` and preserving raw cosine in `cosine`.
- **Explicit skip on failure**: timeouts, missing configuration or API keys,
  network errors, non-200 responses, and invalid payloads skip cleanly and
  return `[]` with a structured `memory_search_skipped` warning. There is no
  silent fallback to raw cosine scores or local Markdown keyword scanning.

## Preserved Assets

- **Historical calibrations**: earlier decision-model threshold rulings are
  preserved in [decision](../../../../../docs/decisions/agents/context/recall/2026-10-18-passive-recall-threshold.md).

## Related Docs

- [Memory-Indexer — Memory Pool Vector Index](memory-indexer.md)
- [Memory Search](../memory_search/memory-search.md)
