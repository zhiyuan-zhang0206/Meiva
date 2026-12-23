# Memory-indexer entry configuration ownership

The service entry is the explicit launch: every input comes from its flags
(`cli.py`; defaults derive from `MEIVA_HOME`) and `GEMINI_API_KEY` from
the host credentials file named by `--credentials-file`, read with the shared strict reader
(`meiva/support/credentials.py`).
`--require-api-key` fails the start when `GEMINI_API_KEY` is missing. The
sidecar spec carries `--credentials-file` and renders `--require-api-key` only when
`GEMINI_API_KEY` is present, from `host.json` `credentials_file` and `deploy.sidecars.memory-indexer`. The unit's plist carries those flags; there is no
configuration owner, no secret in the plist environment and no remote configuration fetch. The
pidfile and health port come from the flag-built `ServiceEndpoint`. Before running, the entry
opens the stderr sink and `<home>/logs/memory_indexer.log` and routes stdlib logging into them
(`start_process_logging`, no event pipeline); memory-search does the same with
`memory_search.log`.

`run` reads the provider and backend inputs (`MemoryIndexerInputs`) once and passes
the values down; the watched memory root is a value `main` hands to `run`, resolved
once. A changed setting reaches the daemon on restart.

Loop tuning is a frozen `MemoryIndexerConfig` (`loop_interval_s`,
`patrol_interval_s`, `retry_backoff_s`, `retry_limit`, `excluded_basenames`,
`reconcile_chunk_paths`, `batch_size`; defaults are the production values).
`main` constructs it and passes it to `run`, which hands it to the patrol loop,
each pass (`reconcile`) and `process_paths`. No module constant holds these
values; a test that needs a small batch or a short interval constructs its own
config.
