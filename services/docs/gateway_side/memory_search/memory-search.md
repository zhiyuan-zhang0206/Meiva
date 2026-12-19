# Memory Search — NumPy Service

## What is it
A standalone local process (`python -m services.derived.memory_search.daemon`) serving
the memory search HTTP API on `127.0.0.1:19531` . The
indexer daemon and the gateway both dial it over HTTP, so the
numpy backend needs no cross-process shared state: this one process owns the
in-memory matrix (~2k rows x 3072 dims float32 ≈ 24MB) and its npz
persistence.

**Deployment**: runs as the `memory-search` launchd sidecar
(`io.meiva.host.<node>.sidecar.memory-search`); its plist is installed outside
this repo, and `host_deploy` discovers and reloads the installed unit. See
[Background services](../../services.md).

## Core Responsibilities
- **Exact search**: one matrix product per query over every row, aggregated
  per path (the response lists `hits`: each file's best row as path, kind,
  chunk_idx and cosine score) — no approximate index, so its results are the reconciliation
  baseline
- **Persistence**: every mutation rewrites `$MEIVA_HOME/memory-search/vectors.npz`
  atomically (tmp file + rename) before acking — a kill-after-ack never loses
  a row; a fresh service loads the file at boot and the indexer's next patrol
  fills what disk says
- **Broken cache never raises**: a torn, foreign or width-mismatched npz loads
  empty instead of raising — the pool is the source of truth and the indexer's
  next patrol rebuilds it; a raise would crash-loop the sidecar into the same
  broken file on every launch. An absent `last_success_at` / `last_save_seconds`
  in an event means "not yet", never zero
- **Local binding**: only `127.0.0.1`, no LAN ports

## Key Dependencies
- [Memory-Indexer — Memory Pool Vector Index](../memory_indexer/memory-indexer.md) — writer (indexer daemon) and reader (gateway search)
- Launchd `KeepAlive` restarts the sidecar.

## Entry Points
- `services/derived/memory_search/daemon.py` — `.venv/bin/python -m services.derived.memory_search.daemon`
- `services/derived/memory_search/app.py:build_app()` — the FastAPI app (upsert / upsert_batch / delete / delete_stale_batch / meta / search / healthz); `delete_stale_batch` is the tail-cleanup companion to `upsert_batch` (issue #1946)

## Notes
- Port: `MEIVA_MEMORY_SEARCH_PORT` (default 19531), URI: `MEIVA_MEMORY_SEARCH_URI`
- Data dir: `MEIVA_MEMORY_SEARCH_DATA_DIR` (default `$MEIVA_HOME/memory-search/`)
- The daemon entry receives every value from flags (`--home` defaults to `MEIVA_HOME`) through `parse_explicit_config`; the values are restart-bound. `daemon.build_server(config)` loads the store and returns the server, and `run(config)` serves it.
- The store width/fingerprint come from `embeddings.factory.get_descriptor(name, revision=...)` with the configured name; these metadata-only paths do not construct an embedding provider or load a model catalog. The entry passes the descriptor width to `build_app(store, max_batch_rows, embedding_dim=...)`; each app owns its vector schema bounds, with no configuration read during module import.
- Selected via `MEIVA_MEMORY_SEARCH_BACKEND=numpy` (`services/derived/memory_indexer/backends/factory.py`)
- **Health endpoint**: `/healthz` returns `{"status": "ok"}`; no healthcheck in
  this tree probes it, and launchd `KeepAlive` restarts the sidecar when the
  process exits.
- **Growth boundary**: upsert copies the full matrix (`np.vstack`) and every
  mutation rewrites the whole npz, so cold-start rebuild is quadratic in rows
  — fine at the current pool scale (~2k rows, tens of seconds), not at 5k+;
  a bulk-upsert endpoint (batch rewrite, single save) is the known cure if the
  pool outgrows the single-digit-thousands range

## Process composition

`main` parses every value from flags through `parse_explicit_config` (`--home`
defaults to `MEIVA_HOME`). `_main_explicit` opens the stderr and file log sinks
(`start_process_logging`), claims the pidfile (exiting 1 when another daemon
holds it), serves through `_serve`, and leaves through `hard_exit`. `_serve`
runs `run(config)` under `asyncio.Runner`: `run(config)` loads the store in a
thread and serves uvicorn; SIGTERM arrives as `KeyboardInterrupt`,
`cancel_and_drain` cancels and awaits the remaining loop tasks, drain failures
make the exit code 1, and the pidfile is removed. The store holds no database
connection or startup gate.

## Embedding-space consistency

The versioned `/v1` index protocol requires `x-meiva-embedding-space` on metadata, search and all mutations. A missing or mismatched value is HTTP 409; health and statistics remain readable. Startup ignores derived caches containing another fingerprint, including same-width models. Legacy unversioned paths are absent; new clients refuse old services before writing. This makes mixed gateway/indexer/store generations fail closed. See [EmbeddingGemma 2 HTTP Provider](../memory_indexer/embeddinggemma.md).
