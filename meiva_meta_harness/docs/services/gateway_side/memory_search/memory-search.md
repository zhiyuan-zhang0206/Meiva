# Memory Search — NumPy Service

## What is it
A standalone local process (`python -m meiva_meta_harness.derived.memory_search.daemon`) serving
the memory search HTTP API on `127.0.0.1:19531` . The
indexer daemon and the Host both dial it over HTTP, so the
numpy backend needs no cross-process shared state: this one process owns the
in-memory matrix (rows x 3072 dims float32) and its npz
persistence.

**Deployment**: runs as the `memory-search` launchd sidecar
(`meiva.host.<node>.sidecar.memory-search`); `host_deploy` renders and
installs its plist from the unit-spec table and reloads the unit. See
[Background services](../../services.md).

## Core Responsibilities
- **Exact search**: one matrix product per query over every row, aggregated
  per path (the response lists `hits`: each file's best row as path, kind,
  chunk_idx and cosine score) — no approximate index, so its results are the reconciliation
  baseline
- **Persistence**: every mutation that changes a row rewrites `$MEIVA_HOME/memory-search/vectors.npz`
  atomically (tmp file + rename) before acking — a kill-after-ack never loses
  a row; a fresh service loads the file at boot and the indexer's next patrol
  fills what disk says
- **Only rankable vectors**: a row whose vector has a zero or non-finite norm, and a query
  without a finite norm, are refused with HTTP 422, because their cosine would be NaN
- **Broken cache never raises**: a torn, damaged, foreign or width-mismatched npz loads
  empty instead of raising — the pool is the source of truth and the indexer's
  next patrol rebuilds it; a raise would crash-loop the sidecar into the same
  broken file on every launch. An absent `last_success_at` / `last_save_seconds`
  in an event means "not yet", never zero
- **Binding & auth**: defaults to `127.0.0.1`. When deployed as a fleet-level shared service (`bind_host` inside `protected_peer_network`, `require_auth=true`), `/v1/*` and `/stats` require `Authorization: Bearer <meiva.token>` while write endpoints (`/v1/upsert*`, `/v1/delete*`) stay restricted to loopback clients.

## Key Dependencies
- [Memory-Indexer — Memory Pool Vector Index](../memory_indexer/memory-indexer.md) — writer (indexer daemon) and reader (Host memory search)
- Launchd `KeepAlive` restarts the sidecar.

## Entry Points
- `meiva_meta_harness/derived/memory_search/daemon.py` — `.venv/bin/python -m meiva_meta_harness.derived.memory_search.daemon`
- `meiva_meta_harness/derived/memory_search/app.py:build_app()` — the FastAPI app (loopback-only upsert / upsert_batch / delete / delete_stale_batch, meta, search, Stage-1 `search_text` with exclusions, Stage-2 `rerank` via `gemini-decision-2`, stats, healthz); `delete_stale_batch` is the tail-cleanup companion to `upsert_batch`

## Notes
- Port: derived from `host.json` `memory_search_uri` (default `http://127.0.0.1:19531`)
- Data dir: `--data-dir` from `host.json` `deploy.sidecars.memory-search.data_dir`
  (default `$MEIVA_HOME/memory-search/` when launched directly)
- The daemon entry receives every value from flags (`--meiva-home` defaults to `MEIVA_HOME`) through `parse_explicit_config`; the values are restart-bound. `daemon.build_server(config)` loads the store and returns the server, and `run(config)` serves it.
- The store width/fingerprint come from `base.api_contracts.harness.model.embedding_space.GEMINI_DESCRIPTOR` (`gemini-embedding-2`, 3072d); these metadata-only paths do not construct an embedding provider or load a model catalog. Query embedding on `POST /v1/search_text` uses `base.embeddings.gemini.GeminiQueryEmbedder` and Stage-2 reranking on `POST /v1/rerank` uses `meiva_meta_harness.derived.memory_search.decision_client.GeminiDecisionReranker`, both reading `GEMINI_API_KEY` from `--credentials-file` and imported lazily inside `daemon.py` builders to keep `httpx` out of module import. The entry passes the descriptor width to `build_app(store, max_batch_rows, embedding_dim=...)`; each app owns its vector schema bounds, with no configuration read during module import.
- **Health endpoint**: `/healthz` returns `{"status": "ok"}`; no healthcheck in
  this tree probes it, and launchd `KeepAlive` restarts the sidecar when the
  process exits.
- **Growth boundary**: upsert copies the full matrix (`np.vstack`) and every
  mutation rewrites the whole npz, so cold-start rebuild is quadratic in rows
  — fine for a pool of a few thousand rows, not well beyond that;
  a bulk-upsert endpoint (batch rewrite, single save) is the known cure if the
  pool outgrows that range

## Process composition

`main` parses every value from flags through `parse_explicit_config` (`--meiva-home`
defaults to `MEIVA_HOME`). `_main_explicit` opens the stderr and file log sinks
(`start_process_logging`), claims the pidfile (exiting 1 when another daemon
holds it), serves through `_serve`, and leaves through `hard_exit`. `_serve`
runs `run(config)` under `asyncio.Runner`: `run(config)` loads the store in a
thread and serves uvicorn; SIGTERM arrives as `KeyboardInterrupt`,
`cancel_and_drain` cancels and awaits the remaining loop tasks, drain failures
make the exit code 1, and the pidfile is removed. The store holds no database
connection or startup gate.

## Embedding-space consistency

The versioned `/v1` index protocol requires `x-meiva-embedding-space` on metadata, search and all mutations. A missing or mismatched value is HTTP 409; health and statistics remain readable. Startup ignores derived caches containing another fingerprint, including same-width models. Legacy unversioned paths are absent; new clients refuse old services before writing. This makes mixed Host/indexer/store generations fail closed.
