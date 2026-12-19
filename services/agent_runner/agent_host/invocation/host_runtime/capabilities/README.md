# Host capabilities

`HostCapabilityService` (`service.py`) is the single owner, on one host, of the
capabilities that both host transports offer:

- the host SDK socket (`host_runtime/sdk/host_sdk.py`, `HostSDKServer`), which the
  agents this host launched dial through `HostSDKClient`
  (`base/agents/incarnation/host_sdk.py`);
- the `/mcp` tools of the external MCP bridge
  (`host_runtime/interactions/external_mcp_bridge.py`, `HostExternalMcpBridge`),
  which external sessions call.

Neither transport holds capability logic of its own. Each validates its own wire
and calls the service.

| Capability | Service method | SDK socket request | `/mcp` tool | SDK entry |
|---|---|---|---|---|
| Read the collaboration directory | `list_agents(query)` | `ReadAgentDirectory` | `list_agents` | `meiva.agents.list_agents` |
| Create a schedule | `create_schedule(spec, creator=...)` | `CreateSchedule` | `create_schedule` | `meiva.schedules.at` / `cron` / `every` |
| Manage a schedule | `manage_schedule(id, action)` | `ManageSchedule` | `manage_schedule` | `meiva.schedules.enable` / `disable` / `cancel` / `run_now` |
| Set an external agent's label | `set_label(agent, label)` | (none) | `set_label` | (none) |
| Search the memory pool | `memory_search(query, k=..., purpose=...)` | `SearchMemory` | `memory_search` | `meiva.memory.search`, passive recall |
| Read the birth chain | `born_chain(agent)` | `ReadBornChain` | (none) | `meiva_memory` inheritance |

## Layout

- `decisions.py` (strict) decides which agent a new schedule targets, that it
  runs on this host, and how a stored schedule row reads as a
  `meiva.schedules.Schedule`.
- `schedule_rows.py` builds the row a message schedule is stored as (zone,
  trigger validation, first fire) and the wire dict a stored row is answered
  with. It touches the schedule engine's types, so it is not part of the
  strict decisions.
- `reads.py` (strict) shapes the memory hits a search answers with and walks the
  birth chain from the recorded birth parents. A cycle, or a chain deeper than
  `BORN_CHAIN_MAX_DEPTH`, raises.
- `memory.py` is the memory-search sidecar client. It runs semantic search
  (EmbeddingGemma query embedding plus the sidecar's vector index) and the
  sidecar's text search, and falls back to a local Markdown scan of the pool.
- `service.py` is the effect shell. It creates, lists and manages schedules
  through the `HostScheduleEngine`, collects the peer directory, and runs
  memory search under the caller's deadline. The bridge supplies its handles.
- `directory.py` collects the provider roster and cluster summaries.
  `bindings.py` mounts this capability for the SDK socket and the MCP connector.
  MCP discovery and dispatch use the binding's generated schemas and callable.
- `sdk_routes.py` answers the socket requests. It checks the caller's
  `sdk_disable` grant (`schedules.<trigger>`, `schedules.<operation>`,
  `memory.search`; the birth chain is ungated), checks that the caller's launch
  is still active, and maps a `LookupError` to the refusal the client turns back
  into one (`unknown_alias`, `schedule_not_found`).
- `schedule_engine.py` composes the `HostScheduleEngine` inside the host
  process: its database, delivery and script-launch ports, the engine task, the
  schedule routes.

## Contract

- A schedule created over the socket belongs to the calling agent: it is an
  agent schedule in the caller's own `agent.db`, and the target defaults to the
  caller. A `/mcp` caller has no agent of its own, so it names a target and the
  schedule is a node schedule in `host.db`. The engine fires both, to a local or
  a remote target. A target that is an external agent is refused when the
  schedule is created.
- A caller lists, reads and manages only its own scope: the calling agent's
  schedules over the socket, the node's over `/mcp`. A schedule runs on the host
  that creates it. Without a `timezone` a schedule takes the host's system zone,
  and creation fails when that zone has no IANA name.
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
