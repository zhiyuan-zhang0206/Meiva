# Memory services

This directory indexes the memory and embedding services. They are launchd-managed sidecars on hosts whose
`host.json` configures them, and the Agent Host serves the HTTP API and browser
origin on every host. `host_deploy` renders and installs each configured sidecar
unit's complete argv and closed environment from the typed `host.json` `deploy`
owner (`deploy.sidecars.<kind>`) through its unit-spec
table (`meiva_meta_harness/host_deploy/plist.py:UNIT_SPECS`).

| Sidecar kind | Responsibility | File |
|---|---|---|
| `memory-indexer` | memory pool vector index | [Memory Indexer](memory_indexer/memory-indexer.md) |
| `memory-search` | NumPy exact-search HTTP service | [Memory Search](memory_search/memory-search.md) |

The Agent Host's browser-origin API and web proxy live in
`meiva_meta_harness/browser_http/`; the Next.js web unit is `ui/web`. See
[Background services](../services.md).
