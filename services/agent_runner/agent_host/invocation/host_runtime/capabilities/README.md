# Host capabilities

`HostCapabilityService` (`service.py`) is the single owner, on one host, of the
capabilities that both host transports offer:

- the host SDK socket (`host_runtime/host_sdk.py`, `HostSDKServer`), which the
  agents this host launched dial through `HostSDKClient`
  (`base/agents/incarnation/host_sdk.py`);
- the `/mcp` tools of the external MCP bridge
  (`host_runtime/interactions/external_mcp_bridge.py`, `HostExternalMcpBridge`),
  which external sessions call.

Neither transport holds capability logic of its own. Each validates its own wire
and calls the service.

| Capability | Service method | SDK socket request | `/mcp` tool | SDK entry |
|---|---|---|---|---|
| Create a schedule | `create_schedule(spec, creator=...)` | `CreateSchedule` | `create_schedule` | `meiva.schedules.at` / `cron` / `every` |
| Manage a schedule | `manage_schedule(id, action)` | `ManageSchedule` | `manage_schedule` | `meiva.schedules.enable` / `disable` / `cancel` / `run_now` |
| Set an external agent's label | `set_label(agent, label)` | (none) | `set_label` | (none) |
| Search the memory pool | `memory_search(query, k=..., purpose=...)` | `SearchMemory` | `memory_search` | `meiva.memory.search`, passive recall |
| Read the birth chain | `born_chain(agent)` | `ReadBornChain` | (none) | `meiva_memory` inheritance |

## Layout

- `decisions.py` (strict) decides which agent a new schedule targets, which
  machine it runs on, and how a stored schedule row reads as a
  `meiva.schedules.Schedule`.
- `reads.py` (strict) shapes the memory hits a search answers with and walks the
  birth chain from the recorded birth parents. A cycle, or a chain deeper than
  `BORN_CHAIN_MAX_DEPTH`, raises.
- `memory.py` is the memory-search sidecar client. It runs semantic search
  (EmbeddingGemma query embedding plus the sidecar's vector index) and the
  sidecar's text search, and falls back to a local Markdown scan of the pool.
- `service.py` is the effect shell. It reads and writes the host.db
  `external_schedules` and `external_agents` tables, sends a `run_now` wake
  through the bridge's message route, and runs the memory search under the
  caller's deadline. The bridge builds it in `__post_init__` from its own
  handles.
- `sdk_routes.py` answers the socket requests. It checks the caller's
  `sdk_disable` grant (`schedules.<trigger>`, `schedules.<operation>`,
  `memory.search`; the birth chain is ungated), checks that the caller's launch
  is still active, and maps a `LookupError` to the refusal the client turns back
  into one (`unknown_alias`, `schedule_not_found`).

## Contract

- A schedule created over the socket belongs to the calling agent: the caller is
  the creator, and the target defaults to the caller. A `/mcp` caller has no
  agent of its own, so it names a target. The service stores both kinds in the
  host's `external_schedules` table, and the bridge's schedule loop fires them.
- Schedules that a host read from its local schedule directory or machine
  configuration are read-only here: managing one raises `PermissionError`.
- A recall search (`purpose="recall"`) is answered from the semantic index only.
  With no semantic index configured it answers no hits, so the recall threshold
  only ever compares similarity scores. An agent's own search
  (`purpose="search"`) falls back from semantic search to the sidecar's text
  search and then to the local scan.
- `exclude` drops pool paths before the hits are counted against `k`.
- The birth chain lists the ancestors that have an agent number on this host,
  nearest first. `machine` is this host's node for an ancestor this host runs,
  and `None` for any other ancestor.

## Tests

`tests/` drives the service against a temporary host.db (`service_fixture.py`)
and the socket routes over a real Unix socket, with a child interpreter calling
`meiva.schedules` as a launched agent would (`child_schedules.py`).
