# Host capabilities

`HostCapabilityService` (`service.py`) is the single owner, on one host, of the
capabilities that the host transports offer:

- the host SDK socket (`host_runtime/sdk/host_sdk.py`, `HostSDKServer`), which the
  agents this host launched dial through `HostSDKClient`
  (`base/agents/incarnation/host_sdk.py`);
- the `/mcp` tools of the external MCP bridge
  (`host_runtime/interactions/external_mcp_bridge.py`, `HostExternalMcpBridge`),
  which external sessions call;
- the operator HTTP operations, used by Browser HTTP and the CLI, and relayed to a
  peer by `OperatorRelay` when the Agent lives on another host.

Neither transport holds capability logic of its own. Each validates its own wire
and calls the service. `bindings.py` is the one operation table: every row lands
the operation's key, description, strict input/result contract, principal rule and
dispatch for its SDK socket, MCP and/or operator HTTP binding. The socket routes,
the MCP connector and the host-local operator routes mount those same rows.

| Operation | Service method | SDK socket request | `/mcp` tool | SDK entry |
|---|---|---|---|---|
| Read the collaboration directory | `list_agents(query)` | `ReadAgentDirectory` | `list_agents` | `meiva.agents.list_agents` |
| Read a peer's status | `read_peer_status(target, caller)` | `ReadAgentStatus` | `get_status` | `meiva.agents.get_status` |
| Read a peer's last message | `read_peer_message(target, caller)` | `ReadAgentLastMessage` | `get_last_message` | `meiva.agents.get_last_message` |
| List cluster machines | `list_machines()` | (none) | `list_machines` | (none) |
| Send an agent-to-agent message | `send_message(target, content, caller, operation_key=..., delivery=...)` | `SendToAgent` | `send_message` | `meiva.agents.send_message` |
| Spawn or fork a worker | `spawn_agent(request, caller)` | `SpawnAgent` | `spawn_agent` | `meiva.agents.spawn` |
| Interrupt a peer turn | `interrupt_agent(target, caller, message=..., operation_key=...)` | `InterruptAgent` | `interrupt_agent` | `meiva.agents.interrupt` |
| List the caller's / node's schedules | `list_schedules(caller)` | `ReadScheduleDirectory` | `list_schedules` | `meiva.schedules.list` |
| Read one schedule | `get_schedule(id, caller)` | `ReadScheduleDetails` | `get_schedule` | `meiva.schedules.get` |
| Create a schedule | `create_schedule(spec, creator=...)` | `CreateSchedule` | `create_schedule` | `meiva.schedules.at` / `cron` / `every` |
| Manage a schedule | `manage_schedule(id, action, caller=...)` | `ManageSchedule` | `manage_schedule` | `meiva.schedules.enable` / `disable` / `cancel` / `run_now` |
| Reserve a schedule-process call ordinal | `reserve_schedule_call(process, peer, target)` | `ReserveScheduleCall` | not exposed over /mcp | `meiva.agents.send_message` |
| Send a schedule-process message | `send_from_schedule(process, peer, target, ordinal, content)` | `SendFromSchedule` | not exposed over /mcp | `meiva.agents.send_message` |
| Search the memory pool | `memory_search(query, k=..., purpose=...)` | `SearchMemory` | `memory_search` | `meiva.memory.search`, passive recall |
| Read a shared-memory note | `memory_read(path)` | (none) | `memory_read` | (none) |
| Read the birth chain | `born_chain(agent)` | `ReadBornChain` | (none) | `meiva_memory` inheritance |
| Identify the calling agent | caller identity (`workspace`, alias) | `IdentifyCaller` | (none) | `meiva.self.AGENT_UUID` / `AGENT_ID` |
| Register an external identity | `register_agent(label)` | (none) | `register_agent` | (none) |
| Set the caller's own label | `set_label(query, caller)` | (none) | `set_label` | (none) |
| Read the caller's inbox | `get_inbox(query, caller)` | (none) | `get_inbox` | (none) |
| Acknowledge inbox items | `ack_inbox(query, caller)` | (none) | `ack_inbox` | (none) |
| Publish to the human user | `display_to_user(query, caller)` | (none) | `display_to_user` | (none) |
| Ask the human user questions | `ask(query, caller)` | `AskUser` | `ask` | `meiva.ui.ask` |
| Close an open question | `close_question(query, caller)` | `CloseUserQuestion` | `close_question` | `meiva.ui.close_question` |
| List open questions | `list_open_questions(query, caller)` | (none) | `list_open_questions` | (none) |
| Replace visible steps | `set_steps(query, caller)` / `apply_steps(...)` | `SetSteps` | `set_steps` | `meiva.ui.set_steps` |
| Allocate a shell session | `allocate_shell(request, caller)` | `AllocateShellSession` | (none) | `meiva.shell.sessions.new`, `run_background` |
| Renew a shell session | `renew_shell(request, caller)` | `RenewShellSession` | (none) | `meiva.shell.sessions.renew` |
| Release a shell session | `release_shell(request, caller)` | `ReleaseShellSession` | (none) | `meiva.shell.sessions.kill` |
| List active shell sessions | `list_shells(caller)` | `ListShellSessions` | (none) | `meiva.shell.sessions.list` |
| Complete a background shell | `complete_background_shell(request, caller)` | `CompleteBackgroundShell` | (none) | detached `complete_background_shell` |
| Queue a harness switch | `restart_self(request, caller)` | `RestartSelf` | (none) | `meiva.self.restart` |
| Read the agent's timeline | `read_self_timeline(request, caller)` | `ReadSelfTimeline` | (none) | `meiva.self.timeline` |

### Operator HTTP bindings

Operator operations are rows in the same table with an `operator` binding: the
strict request contract in `operator/contracts.py`, the wire action (for an
`operator-scoped` or peer call), the host-local route path, the placement rule
(`local`, `current`, `routed` or `scoped`) and the `HostCapabilityService`
method. `operator/bindings.py` owns the rows; `routes.py` mounts the local routes
from the table, `CurrentPlacement` routes the current-placement rows and the
`operator-scoped` handler dispatches by action from the same map. Browser HTTP
and the CLI keep their paths, wire shapes and CLI output; they are the edge.

| Operator operation | Action | Host-local route | Placement |
|---|---|---|---|
| Roster (`operator_roster`) | (none) | `/host-local/roster` | local |
| Timeline (`operator_timeline`) | `timeline` | `/host-local/timeline` | routed |
| Submit chat (`operator_send_message`) | `send` | `/host-local/inbox` | routed |
| Agent activity (`operator_activity`) | `activity` | `/host-local/activity` | routed |
| Agent history (`operator_history`) | (none) | `/host-local/history` | local |
| Open questions / answers (`operator_questions`, `operator_answer_questions`) | `questions`, `answer_questions` | `/host-local/questions`, `/host-local/answer_questions` | current |
| Agent steps (`operator_steps`) | `steps` | `/host-local/steps` | current |
| Agent label (`operator_label`) | `label` | `/host-local/label` | current |
| Workspace document / files / attachments (`operator_workspace_document`, `operator_workspace_files`, `operator_attachment`) | `workspace_document`, `workspace_files`, `attachment` | (scoped only) | scoped |
| Slash commands (`operator_commands`) | `commands` | `/host-local/commands` | local |
| Chat view actions (`operator_set_chat_visibility`, `operator_advance_chat_seen`, `operator_mark_chat_unread`, `operator_clear_chat_unread`) | each view action | (scoped only) | scoped |
| Local agent send (`operator_local_send`) | (none) | `/host-local/send` | local |
| Live roster / attention focus (`operator_live_roster`, `operator_attention_focus`) | (none) | `/host-local/operator-live-agents`, `/host-local/attention-focus` | local |
| Host schedules (`operator_schedules_list`, `operator_schedule_item`, `operator_schedule_start`, `operator_schedule_stop`, `operator_schedule_run_now`, `operator_schedule_delete`, `operator_schedule_runs`, `operator_schedule_logs`) | (none) | `/host-local/host-schedules*` | local |
| Host status / usage / balances (`operator_status`, `operator_usage`, `operator_balances`) | (none) | `/host-local/status`, `/host-local/usage`, `/host-local/balances` | local |

`cancel`, `reconcile`, `settle` and `configure` remain on their existing routes
for the later delivery-loop cut. `operator_routing/settle_route.py` stays with
them. `operator_routing/current_placement.py` applies the table row's action and
request model; `operator_routing/label_route.py` and `cluster_roster.py` were
removed because the label write and roster merge now live in the operator
capability. `operator_routing/route_actions.py` holds the LocalRoutes callback
mixin that binds the host state to the rows.

## Layout

- `bindings.py` is the one operation table. Each `OperationBinding` row carries
  the stable operation key, description, optional typed SDK route (strict request
  class, allowed principal, grant metadata/rule, dispatch), optional typed MCP
  tool (strict query and result models, caller rule, callable) and optional typed
  operator binding (strict request contract, action, route path, placement,
  principal, dispatch). `operator/table.py` owns the row record types, the composition
  checks and the row builders. `OPERATIONS` rejects duplicate keys, SDK request
  types, operator actions or local paths, and empty rows at composition, and an
  MCP query whose `caller` field disagrees with its row's caller rule;
  `mcp_tools` enforces that rule before dispatch, verifying a supplied or
  required `caller` through the bridge. `sdk_routes.py`, `mcp_tools` and the
  host-local operator routes mount the same rows. The MCP descriptors are
  generated from the shared base contracts
  (`base/api_contracts/schedule_capability.py`, `memory_search.py`,
  `agent_roster.py`, `peer_capability.py`, `self_capability.py`); the operator
  action vocabulary is in `base/api_contracts/web/operator_capability.py` and
  its wire contracts in `operator/contracts.py`.
- `operator/` is the operator HTTP family: `contracts.py` holds the strict
  request/response models moved from `interactions/operator_contracts.py`,
  `bindings.py` holds the operator binding rows, and `capability.py` holds the
  `OperatorAccess` port, `OperatorCapability` and the `OperatorOperations`
  service methods. The host root supplies the port with the existing effect
  owners (roster, timeline, questions, steps, commands, files, relay, status,
  schedules); the service never imports `routes.py` or the interactions layer.

- `peer.py` holds the `PeerAccess` port the bridge supplies and the peer
  helpers: row resolution over the host directory, on-demand status and last
  message reads (local turn/attached state or node/agent peer calls), the
  external-MCP send/spawn/interrupt effects moved from the deleted
  `interactions/mcp_ops/external_mcp_ops.py`, and the cluster machine
  snapshot. The service never imports the `/mcp` bridge or its interactions.
- `self_capability.py` holds the `SelfAccess` port and the self/UI family:
  identity, label, ordinary and paired-client inbox reads/acks, user
  publications, questions (ask/close/list) and visible steps. The bridge
  supplies the `RecordFreeInbox`, `HostQuestions`, `HostSteps` and client-claim
  handles; SDK callers supply the live claim and question/steps stores the same
  way. Behavior semantics stay in this one module for both transports.
- `lifecycle_capability.py` holds the `LifecycleAccess` port and lifecycle/shell
  family: shell-session allocation, renewal, release, listing and background
  completion, plus the calling agent's harness restart and timeline read. The
  host root supplies `HostShells`, the quota fallback's restart callback and the
  local timeline reader; `LifecycleOperations` adds those service methods to
  `HostCapabilityService`. Shell session storage stays in
  `interactions/host_shells.py`, which no longer carries authorization
  callbacks.
- `callers.py` holds the caller principals (`AgentCaller`,
  `ScheduleProcessCaller`, `ExternalCaller`, `OperatorCaller`), the
  `OperatorAuthorize` scope type and routing facts shared by the table, routes
  and handlers.
- `handlers.py` holds the transport adapters that shape one row's SDK socket or
  `/mcp` request into a service call and its strict wire result. `bindings.py`
  owns the row descriptions, grants, principal rules and contracts that mount
  them.
- `schedule_process.py` holds the SDK session record of one running schedule
  script: its authenticated process identity, schedule id, nominal slot, and the
  ordinal/call state its reserved sends use.
- `mcp_caller.py` holds the MCP caller rule shape check and admission: the
  operation table rejects a query model whose `caller` field disagrees with its
  row's rule, and `mcp_tools` verifies any supplied or required `caller` before
  dispatch.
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
- `memory.py` is the memory-search sidecar client and the vault reader. It runs
  semantic search (EmbeddingGemma query embedding plus the sidecar's vector
  index), the sidecar's text search, and falls back to a local Markdown scan of
  the pool; `memory_read` resolves one relative note path inside the vault and
  refuses traversal, symlinks and non-files.
- `service.py` is the effect shell. It creates, reads, lists and manages
  schedules through the `HostScheduleEngine`, reserves and sends
  schedule-process messages through the host schedule sink, collects the peer
  directory, reads peer status and last messages, lists machines, and runs
  memory search/read. The schedule operations are scoped to their caller; the
  bridge supplies its handles and the `PeerAccess` port.
- `directory.py` collects the provider roster and cluster summaries.
- `sdk_routes.py` dispatches the table's SDK rows against an explicit caller
  principal: `AgentCaller` (an agent process, with its disabled SDK grants and
  live-claim check) or `ScheduleProcessCaller` (a schedule process, with its
  running-slot check). The operator rows dispatch only for an `OperatorCaller`
  (a Browser HTTP session, gateway bearer or cluster peer); `invoke_operator`
  refuses an agent, schedule process or external MCP caller with `403` before
  validating or calling a binding. `routes.py` gives the local rows the local
  operator principal and `apply_operator` gives scoped/peer calls the
  `OperatorCaller`; `OperatorAccess` supplies the effect owners. It checks that the principal class matches the row,
  checks an agent row's grant (`schedules.<trigger>`, `schedules.<operation>`,
  `schedules.list`, `schedules.get`, `memory.search`, `agents.list_agents`,
  `agents.get_status`, `agents.get_last_message`, `agents.send_message`,
  `agents.spawn`, `agents.interrupt`, `self.restart`, `self.timeline`; shell
  session operations and the birth chain are ungated), checks that the caller is
  still active before the dispatch, and mounts the row's dispatch. The agent
  caller's active check also re-authenticates its live SDK process, preserving
  the shell and restart authority check. `spawn_agent` keeps its active check
  inside the birth scope (`spawn_scope`), so a handed-off caller still gets
  `unauthorized` rather than `unavailable`. `shell_complete_background` accepts
  either an agent caller or a detached background completion carrying an agent
  UUID and completion token; the detached path skips the active check and
  verifies the stored token. SDK peer effects receive the caller's live claim
  (`authorize_source`) and birth scope (`spawn_scope`) hooks through
  `AgentCaller`. The binding handlers map `UnknownAgentError` to
  `unknown_alias` and `ScheduleNotFoundError` to `schedule_not_found`; any other
  failure, including an internal `LookupError` from an effect, reaches the SDK
  as `unavailable`. The directory row keeps its service-unavailable reason
  (`unavailable` versus `cluster_unavailable`); the directory, peer-read,
  schedule-send and self-timeline rows recheck the active claim after the call.
- `schedule_engine.py` composes the `HostScheduleEngine` inside the host
  process: its database, delivery and script-launch ports, the engine task, the
  schedule routes.

## Contract

- A schedule created over the socket belongs to the calling agent: it is an
  agent schedule in the caller's own `agent.db`, and the target defaults to the
  caller. A `/mcp` caller has no agent of its own, so it names a target and the
  schedule is a node schedule in `host.db`; an optional verified `caller` records
  the external creator. The engine fires both, to a local or a remote target. A
  target that is an external agent is refused when the schedule is created.
- A caller lists, reads and manages only its own scope: the calling agent's
  schedules over the socket, the node's over `/mcp`. A schedule runs on the host
  that creates it. Without a `timezone` a schedule takes the host's system zone,
  and creation fails when that zone has no IANA name. MCP schedule arguments are
  strict: unknown keys, wrong types, malformed triggers and out-of-range `k` or
  schedule IDs fail before any effect.
- A recall search (`purpose="recall"`) is answered from the semantic index only.
  With no semantic index configured it answers no hits, so the recall threshold
  only ever compares similarity scores. An agent's own search
  (`purpose="search"`) falls back from semantic search to the sidecar's text
  search and then to the local scan. MCP `memory_search` answers the same shared
  pool search with `k` from 1 to 50 (default 5).
- `memory_read` reads one canonical vault-relative note and refuses absolute
  paths, `~`, backslashes, `..` traversal, symlinks and non-files.
- `exclude` drops pool paths before the hits are counted against `k`.
- The birth chain lists the ancestors that have an agent number on this host,
  nearest first. `machine` is this host's node for an ancestor this host runs,
  and `None` for any other ancestor.
- Peer operations are addressed and identified by UUID/alias/label only; a peer
  row carries no agent kind or harness. MCP `get_status`, `get_last_message`,
  `send_message`, `spawn_agent`, `interrupt_agent` and `list_machines` take
  strict generated schemas, need bearer authentication and reject unknown fields
  and wrong types; `list_machines` is MCP-only. Only `send_message` and
  `spawn_agent` require a verified `caller` (header agreement plus a known
  agent); reads and `interrupt_agent` take no `caller`. `get_status` reads an
  attached Antigravity home's live status once on demand and reports
  `unavailable` when it cannot be observed, while a remote status read maps peer
  failures and a missing peer route to `unavailable`. Over the socket, all peer
  operations require an agent principal (a schedule process is refused), honor
  their `agents.*` grants, and the reads recheck the live claim after the read.
  An SDK `send_message` or `interrupt_agent` passes a UUID target straight to
  delivery or peer calls, whose locator can find a remote agent not yet in the
  local summaries, and resolves only legacy aliases through `routing`.
  The external `/mcp` effects resolve every target through `routing` because
  their delivery routes by local summaries and route snapshots, not a locator.
  `send_message` enqueues through the agent outbox as `agent:<caller>` for an
  SDK agent, while the MCP external path accepts locally or delivers through the
  node/remote route with a generated key when absent. Both paths accept the
  optional strict `delivery` choice (`steer` also asks a running turn to flush
  all pending messages together at its next tool-call boundary, `queue` only
  enqueues for the next steer or turn end) and carry it into the target's
  `InboundRequest`; an omitted choice is normalized only there, to `steer`.
  `spawn_agent` uses the
  live birth scope for SDK local children and remote spawn authorization; the
  external path resolves `fork_from`, records the spawner and returns the
  strict result fields (remote `uuid` may be null, absent `fork_from` omitted).
  `interrupt_agent` uses the SDK peer-call intent/replay path for an agent and
  the external node path for a verified or callerless MCP request, whose local
  message/queue and cancel paths or remote default reason keep their distinct
  effect semantics.
- Self/UI operations report only `agent_uuid`, `agent_alias` and `label` for
  an agent row; no harness kind is exposed, and a caller self-identifies by
  UUID. Over `/mcp`, every self/UI tool except `register_agent` requires a
  verified `caller` (known agent UUID plus `X-Meiva-Agent-UUID` agreement when
  supplied), and an ordinary cluster agent is refused its own runtime's tools
  unless its home is record-free or it presents the current paired client
  binding. `register_agent` is refused until the operator provisions the
  identity; returning conversations reuse their UUID. Over the socket,
  `identity`, `ask_user`, `close_user_question` and `set_steps` require an
  agent principal (a schedule process is refused), honor their `self.AGENT_ID`
  / `self.AGENT_UUID` (both) and `ui.*` grants, and carry the caller's live
  claim into the question/steps stores. No MCP self-tool accepts unknown
  fields or wrong types; their `inputSchema` and `outputSchema` come from the
  strict contracts. The paired-client paths keep their binding/cascade/native
  key rules, including one-id client-inbox ACKs and the proved-final claim.
- Shell sessions and harness lifecycle operations require an agent principal (a
  schedule process is refused). Shell allocation, renewal, release and listing
  are ungated and unavailable without a configured shell store; shell errors
  keep `shell_not_found` and `shell_expired`, and background completion's
  detached path requires both the agent UUID and completion token before the
  stored token is verified. `self_restart` honors `self.restart` and answers
  `unauthorized` without a restart hook; `self_timeline` honors `self.timeline`,
  answers `unavailable` without a reader, and rechecks the live claim after the
  read.
- Operator HTTP operations keep their existing paths, wire shapes, CLI and
  alias routing. The table row owns the strict request contract, placement and
  authority rule: `current` rows resolve the Agent's current placement through
  `CurrentPlacement` and authorize the local host scope; `routed` rows relay to
  the Agent's host and fall back to the local effect; `scoped` rows are reached
  only through `operator-scoped` (and a peer relay) with the expected Agent
  checked centrally; `local` rows are host-only operator reads/commands. The
  Agent's number is resolved in the host before the row runs; hidden workers
  resolve like any Agent. The Browser HTTP session or bearer authenticates the
  operator principal, while agents and external MCP callers have no operator
  binding path. Status, usage, balances and host schedules are rows of the same
  table. Agent rows expose only UUID, alias and label; no harness kind is
  exposed to peers.
- A running schedule process reserves an ordinal and sends a message to any
  cluster agent by its legacy number. Only the process the engine lists as the
  run's current slot is admitted; an ordinary agent socket caller is refused,
  and the operations are not exposed over /mcp. An unknown target is
  `unknown_alias`. A send must reuse an ordinal that process reserved for that
  target: a repeated ordinal and content reuses the schedule delivery key,
  while another target or content is an operation conflict. The reservation
  belongs to the calling peer process's identity within the run. Delivery goes
  through the host schedule sink; send is unavailable without a sink
  (`reserve_schedule_call` still succeeds).

## Tests

`tests/` drives the service against a temporary host.db (`service_fixture.py`)
and the socket routes over a real Unix socket, with a child interpreter calling
`meiva.schedules` as a launched agent would (`child_schedules.py`). The direct
service tests cover peer status, last message and machine reads; the bridge and
external MCP tests drive the same operation table through authenticated `/mcp`
calls and verify the generated descriptors. The SDK authority and socket tests
drive the peer-read, peer-effect, self/UI, lifecycle/shell and schedule-process
rows through the real socket with a running schedule slot and a bridge-mounted
service. The peer
socket, bridge and direct service tests cover the strict contracts, caller
claims, birth scope, remote status/spawn/interrupt calls and exact result keys.
The external-MCP bridge and interactions tests cover the self/UI family through
authenticated `/mcp`: record-free and paired-client success, strict output
schemas, header disagreement, unknown caller and ordinary-agent refusal, plus
the SDK agent/schedule-process refusals. `tests/test_operator_bindings.py`
covers the operator rows' strict contracts, unique action/route composition and
per-principal refusal for agent, schedule-process and external MCP callers,
plus the operator session gate; `tests/test_operator_steps.py` covers an
operator route's scope and placement refusals, and the peer/browser tests drive
the mounted operator routes and relays end to end.
