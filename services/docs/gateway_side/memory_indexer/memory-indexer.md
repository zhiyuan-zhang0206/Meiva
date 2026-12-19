# Memory-Indexer — Memory Pool Vector Index

## What is it
Semantic indexing daemon for the memory pool — patrols `**/*.md` under `memory_dir()` (`$MEIVA_HOME/vault/memory`, or `--memory-dir`) every `patrol_interval_s`, vectorizes them with the configured embedding provider (Gemini Embedding 2 by default, `--embedding-backend`) and stores them in the selected backend (numpy via `--search-backend`), backing `meiva.memory.search()`.

**Deployment**: installed as the `memory-indexer` launchd sidecar
(`io.meiva.host.<node>.sidecar.memory-indexer`) on hosts where its plist is
installed; see [Background services](../../services.md).

## Core Responsibilities
- **Periodic patrol (the only refresh path)**: every `patrol_interval_s` (15 minutes) diff the pool against the backend by **content hash vs stored record**, embed changes and purge deletions in file-granular chunks that beat liveness. The first pass is due immediately (a fresh backend rebuilds); there is no filesystem-event path. A pass logs its scan / compare / embed durations, warns when it outlives the interval, and never overlaps the next.
- **Bounded retry**: a failed pass retries after `retry_backoff_s` doubling, at most `retry_limit` times; then it is marked over-limit and returns to the normal interval. Over-limit only stops the fast retries — the paths stay pending, so a cleared failure still converges.
- **Batch liveness**: `_process_paths` beats at entry and before every embed, delete, stale-row cleanup and upsert, on both success and partial failure. The ceiling is `max(180s, max(provider worst batch, backend batch-commit budget) + 30s)`. The factory pairs each provider with its budget. Each Gemini attempt, sync or async, runs under an asyncio cancellation deadline equal to the configured timeout; the budget includes retry backoff, capped Retry-After and both jitter terms. Defaults: 606s batch / 636s ceiling. Beats prevent multiple embeds, commit tails or delete-only batches accumulating past the ceiling; NumPy's 300s upsert fits independently.
- **Health lag**: `/healthz` carries `index` (`pending_paths` = not caught up, `consecutive_failures`, `over_limit`, `last_success_at`), and each pass emits one bounded `memory_index_patrol` telemetry event. Informational only — 200/503 stays with liveness, so an outage never becomes a restart loop.
- **Navigation files excluded**: `MEMORY.md` and each `index.md` never enter the index (exact basename, `excluded_basenames`).
- **Sizing, pruning and exclusion rationale**: [Memory-Indexer — interval, backoff and pruning rationale](memory-indexer-sizing.md)
- **Package layout**: `daemon.py` (main loop), `embeddings/` (provider contract + Gemini/EmbeddingGemma HTTP adapters + factory switch `--embedding-backend`), `backends/` (numpy storage behind `--search-backend`)

- **Local text embeddings**: [EmbeddingGemma 2 HTTP Provider](embeddinggemma.md) describes the raw-input HTTP protocol, pinned artifact identity and safe index switching.

## Key Dependencies
- `services/derived/memory_indexer/backends/numpy.py` — numpy backend over the local exact-search service (19531)
- [Language Model Provider Layer](../../../../base/lm/docs/lm/lm.md) — Gemini API (`GEMINI_API_KEY` in the host credentials file named by `--credentials-file`)

## Entry Points
- `services/derived/memory_indexer/daemon.py` — main loop; `cli.py:parse_explicit_launch` builds `ExplicitLaunch` and `MemoryIndexerInputs` from flags and the `--credentials-file` host credentials file, and `daemon.main` runs it
- `services/derived/memory_indexer/embeddings/factory.py:get_provider()` — provider switch (`--embedding-backend`)
- `services/derived/memory_indexer/embeddings/gemini.py:GeminiEmbeddingProvider` — Gemini Embedding 2 adapter (batch + query embeds)
- `services/derived/memory_indexer/backends/factory.py:get_backend()` — backend switch (`--search-backend`)

## Notes
- The index reads the Vault checkout's notes at `memory_dir()` (`$MEIVA_HOME/vault/memory`) unless `--memory-dir` names another directory
- Rows are one per **chunk**: the folded `pk` (`{path}\x1f{kind}\x1f{chunk_idx}`), `path`, `kind` (`desc` = frontmatter description / `body` = body chunk), `chunk_idx`, `mtime` (stored, never compared), `content_hash` (the patrol compares it against the file's sha256), the provider fingerprint, and the vector (width = the provider's dim)
- A file indexes as 0-or-1 `desc` row + N `body` chunks (~1800 chars each, ~200-char overlap, paragraph-boundary aware) — a separate description row keeps short entity-bearing frontmatter lines searchable, which whole-file embedding diluted
- **Full-file replacement**: a file commits only after all its current chunks embed successfully; stale-tail deletion precedes upsert so failed writes remain dirty. See [Memory Index File Replacement](file-replacement.md) (issue #1946).
- **Read path**: best chunk per file, then decision-model ranking — [Memory Search Read Path — Retrieval and Decision-Model Ranking](memory-rerank.md)
- A vector width other than the configured provider's dim is detected at connect/boot: the numpy store starts empty, and the first patrol refills the index
- **Backend provisioning and availability**: [Memory Indexer Backend Provisioning](backend-provisioning.md)
- `host_deploy` renders `--credentials-file <absolute path>` and `--require-api-key` into the sidecar's unit spec from `host.json` `credentials_file`. The daemon reads `GEMINI_API_KEY` and `MEIVA_EMBEDDINGGEMMA_API_KEY` from that file with the shared strict reader; `--require-api-key` fails the start when the selected backend's key is missing.
- Launch inputs are read once by `cli.py:parse_explicit_launch` and passed as values (provider/backend names, embed timeout, key, search URI, memory root); `run` builds the model catalog from the home and resolves the provider before binding healthz. Each is restart-bound. NumPy dials its URI. Metadata uses `factory.get_descriptor(name)`. Unknown setup/request/accounting failures propagate without replaying successful HTTP calls. Strict plans decide from values: `patrol_plan` (next pass, liveness ceiling), `rerank_plan` (state text, order).
- Gemini uses a fresh `httpx.AsyncClient` per sync attempt; loop shutdown leaves stalled DNS threads in the background. Sync/async calls classify error headers before reading bodies, preserving status and Retry-After. Cancellation covers headers, compressed bodies and framing.
- **Two retry policies, split by call site** (`embeddings/gemini.py`): `_EMBED_POLICY` (4 attempts, 1→2→4→8s) for the daemon's document embeds — no caller deadline, resilience = the retry; `_QUERY_EMBED_POLICY` (2 attempts, 1s) for search query embeds, which run inside the gateway endpoint's own deadline and are retried by the caller, not the embed
- The gateway search endpoint sizes its query-embed concurrency gate from `MEIVA_MEMORY_SEARCH_MAX_CONCURRENCY` and fails a request fast (503, `indexer_unavailable`) when a gate permit is not free within `MEIVA_MEMORY_SEARCH_ACQUIRE_TIMEOUT_SECONDS` (~1s) — a congested gate degrades instead of queueing requests until the search deadline

- NumPy protocol calls require `x-meiva-embedding-space`; missing/mismatched generations fail with HTTP 409. Same-width caches from another fingerprint start empty.
