# Memory Indexer Backend Provisioning

The memory search backend in this tree is `numpy`, served by the
`memory-search` launchd sidecar (`services/derived/memory_search/daemon.py`).
`MEIVA_MEMORY_SEARCH_BACKEND` selects the backend from
`services/derived/memory_indexer/backends/factory.py`; an unknown name fails
fast, and `services/derived/memory_indexer/backends/probe.py` checks the
selected service's `GET /meta` before the indexer's connect retry loop.

The NumPy store keeps its matrix in `services/derived/memory_search` and
persists it to `$MEIVA_HOME/memory-search/vectors.npz`. A vector width other
than the configured provider's dimension is detected at connect/boot: the store
starts empty and the next patrol refills it. The sidecar must be running before
the indexer or the gateway search endpoint can use it.
