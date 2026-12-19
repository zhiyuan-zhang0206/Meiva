# Gateway-side memory services

This directory indexes the memory and embedding services that were historically
grouped with the gateway capability. The capability flags are legacy labels in
the machine identity; the services are launchd-managed sidecars on hosts where
their plists are installed, and the Agent Host serves the HTTP API and browser
origin on every host. `host_deploy` renders and installs each installed sidecar
unit's plist from its unit-spec table
(`services/agent_runner/host_deploy/plist.py:UNIT_SPECS`).

| Sidecar kind | Responsibility | File |
|---|---|---|
| `memory-indexer` | memory pool vector index | [Memory Indexer](memory_indexer/memory-indexer.md) |
| `memory-search` | NumPy exact-search HTTP service | [Memory Search](memory_search/memory-search.md) |
| `embeddinggemma` | local text-embedding HTTP server | [EmbeddingGemma](memory_indexer/embeddinggemma.md) |

The Agent Host's browser-origin API and web proxy live in
`services/agent_runner/browser_http/`; the Next.js web unit is `ui/web`. See
[Background services](../services.md).
