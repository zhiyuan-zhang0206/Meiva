# Memory-Indexer — Memory Pool Vector Index

## What is it
Semantic indexing daemon for the memory pool — patrols `**/*.md` under `memory_dir()` (`$MEIVA_HOME/vault/memory`, or `--memory-dir`) every `patrol_interval_s`, vectorizes them with Gemini Embedding 2 (`gemini-embedding-2`, 3072d) and stores them in the NumPy memory-search service, backing `meiva.memory.search()`.

**Deployment**: installed as the `memory-indexer` launchd sidecar
(`meiva.host.<node>.sidecar.memory-indexer`) on hosts where its plist is
installed; see [Background services](../../services.md).

## Core Responsibilities
- **Periodic patrol (the only refresh path)**: every `patrol_interval_s` (15 minutes) diff the pool against the backend by **content hash vs stored record**, embed changes and purge deletions in file-granular chunks that beat liveness. The first pass is due immediately (a fresh backend rebuilds); there is no filesystem-event path. A pass logs its scan / compare / embed durations, warns when it outlives the interval, and never overlaps the next.
- **Bounded retry**: a failed pass retries after the fixed `retry_backoff_s`, at most `retry_limit` times; then it is marked over-limit and returns to the normal interval. Over-limit only stops the fast retries — the paths stay pending, so a cleared failure still converges.
- **Batch liveness**: `_process_paths` beats at entry and before every embed, delete, stale-row cleanup and upsert, on both success and partial failure. The ceiling is `max(180s, max(embed timeout, backend batch-commit budget) + 30s)`. Each provider makes one request per batch under the configured timeout. Defaults: 60s embed timeout / 300s commit budget / 330s ceiling. Beats prevent multiple embeds, commit tails or delete-only batches accumulating past the ceiling; NumPy's 300s upsert fits independently.
- **Health lag**: `/healthz` carries `index` (`pending_paths` = not caught up, `consecutive_failures`, `over_limit`, `last_success_at`), and each pass emits one bounded `memory_index_patrol` telemetry event. Informational only — 200/503 stays with liveness, so an outage never becomes a restart loop.
- **Navigation files excluded**: `MEMORY.md` and each `index.md` never enter the index (exact basename, `excluded_basenames`).
- **Unaddressable file names are skipped**: a note whose vault-relative path is not already in the form `clean_memory_path` returns (a leading `~` or space, a backslash, a control character, too long) is logged and left out, and the pass goes on with the other notes.
- **Sizing, pruning and exclusion rationale**: [Memory-Indexer — interval, backoff and pruning rationale](memory-indexer-sizing.md)
- **Package layout**: `daemon.py` (main loop), `embeddings/` (the sync Gemini Embedding 2 adapter over shared `base/embeddings/gemini.py`), `backends/` (the NumPy HTTP client and indexer write port)

## Key Dependencies
- `meiva_meta_harness/derived/memory_indexer/backends/numpy.py` — numpy backend over the local exact-search service (19531)
- `base/embeddings/gemini.py` — Gemini embedding API (`GEMINI_API_KEY` in the host credentials file named by `--credentials-file`)

## Entry Points
- `meiva_meta_harness/derived/memory_indexer/daemon.py` — main loop; `meiva_meta_harness/derived/memory_indexer/cli.py:parse_explicit_launch` builds `ExplicitLaunch` and `MemoryIndexerInputs` from flags and the `--credentials-file` host credentials file, and `daemon.main` runs it
- `meiva_meta_harness/derived/memory_indexer/embeddings/gemini.py:GeminiEmbeddingProvider` — Gemini Embedding 2 adapter (batch embeds); logs each call's text and token counts to `memory_indexer.log`, without a price

## Notes
- The index reads the Vault checkout's notes at `memory_dir()` (`$MEIVA_HOME/vault/memory`) unless `--memory-dir` names another directory
- Rows are one per **chunk**: the folded `pk` (`{path}\x1f{kind}\x1f{chunk_idx}`), `path`, `kind` (`desc` = frontmatter description / `body` = body chunk), `chunk_idx`, `mtime` (stored, never compared), `content_hash` (the patrol compares it against the file's sha256), the provider fingerprint, and the vector (width = the provider's dim)
- A file indexes as 0-or-1 `desc` row + N `body` chunks (~600 chars each, ~100-char overlap, paragraph-boundary aware) — a separate description row keeps short entity-bearing frontmatter lines searchable, which whole-file embedding diluted
- **Full-file replacement**: a file commits only after all its current chunks embed successfully; stale-tail deletion precedes upsert so failed writes remain dirty. See [Memory Index File Replacement](file-replacement.md).
- **Read path**: single-hop `POST /v1/search_text` with vault-relative paths and `content_hash` freshness validation — [Memory Search Read Path (Legacy Reranker Retired)](memory-rerank.md)
- A vector width other than the configured provider's dim is detected at connect/boot: the numpy store starts empty, and the first patrol refills the index
- **Backend provisioning and availability**: [Memory Indexer Backend Provisioning](backend-provisioning.md)
- `host_deploy` renders the sidecar's complete argv from `host.json` `deploy.sidecars.memory-indexer`, including `--credentials-file <absolute path>` from `host.json` `credentials_file` and `--require-api-key` only when `GEMINI_API_KEY` is present in that file. The daemon reads `GEMINI_API_KEY` from that file with the shared strict reader; `--require-api-key` fails the start when it is missing.
- Launch inputs are read once by `cli.py:parse_explicit_launch` and passed as values (embed timeout, key, search URI, memory root); `run` constructs `GeminiEmbeddingProvider` from them. Each is restart-bound. NumPy dials its URI. Metadata uses `base.api_contracts.harness.model.embedding_space.GEMINI_DESCRIPTOR`. Unknown setup/request failures propagate without replaying successful HTTP calls. Strict plans decide from values: `patrol_plan` (next pass, liveness ceiling).
- Gemini uses a fresh `httpx.AsyncClient` per sync attempt; loop shutdown leaves stalled DNS threads in the background. Sync/async calls classify error headers before reading bodies, preserving status and Retry-After. Cancellation covers headers, compressed bodies and framing.
- **One request per embed call** (`base/embeddings/gemini.py`, `embeddings/gemini.py`): one HTTP attempt under the configured timeout; the patrol retries dirty paths on its next pass and the search caller owns query retries

- NumPy protocol calls require `x-meiva-embedding-space`; missing/mismatched generations fail with HTTP 409. Same-width caches from another fingerprint start empty.
