# Memory Indexer Backend Provisioning

The memory search backend in this tree is `numpy`, served by the
`memory-search` launchd sidecar (`meiva_meta_harness/derived/memory_search/daemon.py`).
The indexer connects directly to its configured `--search-uri` and validates
the service with one `GET /meta` operation on the versioned index API with the embedding fingerprint.
Connection errors while the sidecar starts are retried within the startup
budget. An incompatible endpoint or embedding fingerprint fails immediately.

The NumPy store keeps its matrix in `meiva_meta_harness/derived/memory_search` and
persists it to `$MEIVA_HOME/memory-search/vectors.npz`. A vector width other
than the configured provider's dimension is detected at connect/boot: the store
starts empty and the next patrol refills it. The sidecar must be running before
the indexer or the Host's memory search can use it.
