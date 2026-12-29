# Host capabilities

`HostCapabilityService` (`service.py`) is the single owner, on one host, of the
capabilities that the host transports offer:

- the host SDK socket (`host_runtime/sdk/host_sdk.py`, `HostSDKServer`), which the
  agents this host launched dial through `HostSDKClient`
  (`base/api_contracts/host/capabilities/host_capability_wire/`);
- the Cloud Personal Agent tools at `/mcp` and Local Bridged tools at
  `/mcp/local`, composed by `HostExternalMcpBridge`
  (`host_runtime/interactions/external_mcp_bridge.py`);
- the user HTTP operations, used by Browser HTTP and the CLI, and relayed to a
  peer by `UserRelay` when the Agent lives on another host.

Neither transport holds capability logic of its own. Each validates its own wire
and calls the service. `bindings.py` is the one operation table: every row lands
the operation's key, description, strict input/result contract, principal rule and
dispatch for its SDK socket, MCP and/or user HTTP binding. The socket routes,
the MCP connector and the host-local user routes mount those same rows.

The generated [capability reference](../../../../../meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md) lists every operation row:
its name, family, caller/principal, surfaces (SDK socket, `/mcp`, user HTTP
route and method), placement, request/response contract names and summary. Regenerate it
with `.venv/bin/python scripts/codegen/dump_capability_reference.py`; the
`capability-reference-fresh` hook fails on drift.

### User HTTP bindings

User operations are rows in the same table with an `user` binding: the
strict request contract in `user/contracts.py`, the wire action (for an
`user-scoped` or peer call), the host-local route path, the placement rule
(`local`, `routed` or `scoped`) and the `HostCapabilityService`
method. `user/bindings.py` owns the rows; `routes.py` mounts the local routes
from the table and the
`user-scoped` handler dispatches by action from the same map. Browser HTTP
and the CLI keep their paths, wire shapes and CLI output; they are the edge.

The selected conversation stream has a separate admission path. The Browser
listener authorizes the session and opens the current host's stream directly or
through the authenticated peer listener. That host checks current placement
before admission and while it sends complete drafts and snapshot invalidations.
The timeline operation serves JSON pages.
The generated [capability reference](../../../../../meiva_builtins/skills/platform/meiva-guide/external-agents/references/capability-reference.md) lists every user row's
route, method, action, placement and request contract.

Each host-local user route validates its request body through the row's
strict contract before dispatch. Malformed JSON or a body that violates the
contract answers `400` with `{"error":"invalid request payload"}`; a handler
that rejects values answers `400` with `{"error":"invalid request values"}`.
Any JSON-equivalent body, such as whitespace-padded `{ }`, is accepted. Status,
usage, balances, attention and schedule routes keep no separate raw-body
validation or per-route error strings.

`cancel` and `configure` remain on their existing routes; `routes.py` relays both to the
Agent's host.
`user_routing/route_actions.py` holds the LocalRoutes callback mixin that binds the host
state to the rows.

## Layout

- `bindings.py` is the one operation table. Each `OperationBinding` row carries
  the stable operation key, family, description, optional typed SDK route (strict
  request and result contracts, allowed principal, dispatch),
  optional typed MCP tool (strict query and result models, caller rule, callable)
  and optional typed user binding (strict request contract, action, route
  path, placement, optional narrower host-local request contract, dispatch).
  `user/table.py` owns the row record types, the composition
  checks and the row builders. `OPERATIONS` rejects duplicate keys, SDK request
  types, user actions or local paths, and empty rows at composition, and an
  MCP query whose `caller` field disagrees with its row's caller rule;
  `mcp_tools` enforces that rule before dispatch, verifying a supplied or
  required `caller` through the bridge. `sdk_routes.py`, `mcp_tools` and the
  host-local user routes mount the same rows. The MCP descriptors are
  generated from the [shared Host capabilities](../../../../../base/api_contracts/host/capabilities/)
  and the [agent roster contract](../../../../../base/api_contracts/host/agents/agent_roster.py). The user
  action vocabulary is in `mmhr/browser_http/contracts/user_capability.py` and
  its wire contracts in `user/contracts.py`.
- `user/` is the user HTTP family: `contracts.py` holds the strict
  request/response models,
  `bindings.py` holds the user binding rows, and `capability.py` holds the
  `UserAccess` port, `UserCapability` and the `UserOperations`
  service methods. The host root supplies the port with the existing effect
  owners (roster, timeline, questions, steps, commands, files, relay, status,
  schedules); the service never imports `routes.py` or the interactions layer.

- `peer.py` holds the `PeerAccess` port the bridge supplies and the peer
  helpers: row resolution over the host directory, on-demand status and last
  message reads (local turn/attached state or node/agent peer calls), the
  external-MCP send/spawn/interrupt effects, and the cluster machine
  snapshot. The service never imports the `/mcp` bridge or its interactions.
- `self_capability.py` holds the `SelfAccess` port and the self/UI family:
  identity, label, Inbox pulls and ACKs, user publications, questions
  (ask/close/list) and visible steps. The Host supplies `ClientInbox` for Cloud
  and Local clients and checks the active Local binding inside the Agent
  transaction on Local self writes. The Bridge delivers the same Inbox through
  the separate [Bridge protocol](../../../../browser_http/bridge/README.md).
- `lifecycle_capability.py` holds the `LifecycleAccess` port and lifecycle/shell
  family: shell-session allocation, renewal, release, listing and background
  completion, plus the calling agent's harness restart and timeline read. The
  host root supplies `HostShells`, the harness restart callback and the
  local timeline reader; `LifecycleOperations` adds those service methods to
  `HostCapabilityService`. Shell session storage stays in
  `interactions/host_shells.py`, which no longer carries authorization
  callbacks.
- `callers.py` holds the caller principals (`AgentCaller`,
  `ScheduleProcessCaller`, `DetachedShellCaller`, `ExternalCaller`,
  `UserCaller`), routing facts, and MCP caller rule shape check and admission:
  the operation table rejects a query model whose `caller` field disagrees
  with its row's rule, and `mcp_tools` verifies any supplied or required
  `caller` before dispatch.
- `handlers.py` holds the transport adapters that shape one row's SDK socket or
  `/mcp` request into a service call and its strict wire result. `bindings.py`
  owns the row descriptions, principal rules and contracts that mount
  them.
- `schedules/decisions.py` (strict) decides which agent a new schedule targets, that it
  runs on this host, and how a stored schedule row reads as a
  `meiva.schedules.Schedule`.
- `schedules/schedule_rows.py` builds the row a new schedule is stored as (zone,
  trigger validation, first fire) and the wire dict a stored row is answered
  with. It touches the schedule engine's types, so it is not part of the
  strict decisions.
- `schedules/operations.py` executes schedule CRUD and `send_from_schedule`
  against `HostScheduleEngine` using the passed host handles.
- `reads.py` (strict) shapes the memory hits a search answers with and walks the
  consecutive ancestors on this Host from the effective parents (the recorded
  birth parent, or the parent a nesting puts in force). A chain ends at the first
  ancestor on another Host (returned as `next`) or at `ANCESTOR_LEVELS_MAX`; a
  cycle ends the walk with no `next`.
- `memory.py` is the two-stage `memory-search` client and vault reader. Stage 1
  issues `POST /v1/search_text` (applying `exclude` and navigation
  basename filtering), verifies each hit's vault-relative path and SHA-256 `content_hash` against the local vault,
  and Stage 2 sends up to 20 fresh candidates plus optional `context_blocks` to
  `POST /v1/rerank` (`gemini-decision-2`), skipping cleanly (`[]` + structured
  warning) on timeout or failure with no cosine or keyword fallback;
  `memory_read` resolves one relative note path inside the vault and refuses
  traversal, symlinks and non-files.
- `service.py` is the effect shell. It creates, reads, lists and manages
  schedules through the `HostScheduleEngine`, sends
  schedule-process messages through the host schedule sink, collects the peer
  directory, reads peer status and last messages, lists machines, and runs
  memory search/read. The schedule operations are scoped to their caller; the
  bridge supplies its handles and the `PeerAccess` port.
- `directory.py` filters and pages the local roster and the current peer directory replies.
- `sdk_routes.py` dispatches the table's SDK rows against an explicit caller
  principal: `AgentCaller` (an agent process), `ScheduleProcessCaller` (a schedule process) or
  `DetachedShellCaller` (an unauthenticated background
  completion carrying an agent UUID and completion token). The user rows
  dispatch only for an `UserCaller`
  (a Browser HTTP session, bearer or cluster peer); `invoke_user`
  refuses an agent, schedule process or external MCP caller with `403` before
  validating or calling a binding. `routes.py` gives the local rows the local
  user principal and `apply_user` gives scoped/peer calls the
  `UserCaller`; `UserAccess` supplies the effect owners. It checks that the principal class matches the row,
  dispatches the row's call. `HostSDKServer` identifies the caller once, when the request arrives:
  the socket peer must descend from a registered Agent process whose Agent this
  host may write, or be a schedule run the engine still lists as running. From
  there on only the Agent's UUID travels. `shell_complete_background` accepts
  either an agent caller or a detached background completion carrying an agent
  UUID and completion token; the detached path verifies the stored token.
  The binding handlers map `UnknownAgentError` to
  `unknown_alias` and `ScheduleNotFoundError` to `schedule_not_found`; the
  socket server maps `ShellNotFoundError`/`ShellExpiredError` to
  `shell_not_found`/`shell_expired`, and any other failure, including an
  internal `LookupError` from an effect, reaches the SDK as `unavailable`. The
  directory row keeps its service-unavailable reason
  (`unavailable` versus `cluster_unavailable`).
  The SDK request union (`HostSDKRequest`) is the one request vocabulary for
  both the client and the dispatch annotation; each request model in
  `base/api_contracts/host/capabilities/host_capability_wire/` and `host_capability_wire.py` declares
  its own socket timeout and response read limit, and the bindings test checks
  every operation table row's SDK request is in that union with its limits.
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
- Only the socket takes a `script`: a script is arbitrary code, so `/mcp` has no such field and
  no user route creates a schedule. An agent's row carries its script text to its owner alone.
- A caller lists, reads and manages only its own scope: the calling agent's
  schedules over the socket, the node's over `/mcp`. A schedule runs on the host
  that creates it. Without a `timezone` a schedule takes the host's system zone,
  and creation fails when that zone has no IANA name. MCP schedule arguments are
  strict: unknown keys, wrong types, malformed triggers and out-of-range `k` or
  schedule IDs fail before any effect.
- Both `purpose="recall"` and `purpose="search"` run the two-stage
  `memory-search` pipeline (`POST /v1/search_text` then `POST /v1/rerank`, no
  cosine or local keyword fallback). On missing
  config, timeout, unreachability, or errors, search skips cleanly and returns
  `[]`. MCP `memory_search` answers the same shared pool search with `k` from 1
  to 50 (default 5).
- `memory_read` reads one canonical vault-relative note and refuses absolute
  paths, `~`, backslashes, `..` traversal, symlinks and non-files.
- `exclude` drops pool paths before the hits are counted against `k`.
- `ancestor_layers` answers the consecutive ancestors on this Host, starting at the
  asked Agent, nearest first, at most the asked `levels`: each layer's UUID, alias,
  label, Host node, `memory/INHERIT.md` path and body (clipped one character over
  the asked cap so a caller can tell truncation), and `next`, the first ancestor
  above them on another Host. A Host answers only for Agents it holds; an Agent
  not on this Host returns no layers.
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
  operations require an agent principal (a schedule process is refused).
  A `send_message` from either caller, and an SDK `interrupt_agent`, pass a UUID
  target straight to delivery or peer calls, whose locator can find a remote agent
  not yet in the local summaries, and resolve only aliases through `routing`.
  The other external `/mcp` effects resolve every target through `routing` because
  their routes use local summaries and route snapshots, not a locator.
  `send_message` sends directly as `agent:<caller>` for an SDK
  agent and for a verified MCP caller alike (an omitted MCP key is generated). It
  answers `delivered` once the message is in the target's inbox and refuses with
  `not_delivered` and the reason otherwise. It accepts the
  optional strict `delivery` choice (`steer` also asks a running turn to flush
  all pending messages together at its next tool-call boundary, `queue` only
  enqueues for the next steer or turn end; an idle target starts one turn with
  its pending queue) and carries it into the target's `InboundRequest`; an omitted
  choice is normalized only there, to `steer`.
  `spawn_agent` authorizes
  the calling parent for SDK local and remote children; the
  external path records the spawner and returns the strict result fields
  (remote `uuid` may be null).
  `interrupt_agent` targets the live turn selected by the host. The target
  stores the outcome with the reason message receipt, so a retry returns the
  original outcome and cannot stop a later turn. A callerless MCP interrupt
  without a reason issues an ephemeral stop to that selected turn.
- Self/UI operations report only `agent_uuid`, `agent_alias` and `label` for
  an agent row; no harness kind is exposed, and a caller self-identifies by
  UUID. Over `/mcp`, every self/UI tool requires a
  verified `caller` (known agent UUID plus `X-Meiva-Agent-UUID` agreement when
  supplied), and an ordinary cluster agent is refused its own runtime's tools
  unless it is a cloud Agent or it presents the current paired client
  binding. The user provisions each cloud conversation's identity, and
  returning conversations reuse their UUID. Over the socket,
  `identity` honors `self.AGENT_ID` and `self.ALIAS` (both); `ask_user`,
  `close_user_question` and `set_steps` honor `ui.ask`, `ui.close_question`
  and `ui.set_steps`. All four require an agent principal (a schedule process
  is refused).
  No MCP self-tool accepts unknown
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
  answers `unavailable` without a reader.
- User HTTP operations keep their existing paths, wire shapes, CLI and
  alias routing. The table row owns the strict request contract and placement:
  `routed` rows relay to the Agent's host and fall back to the local effect (the
  commands row forwards an Agent-scoped query and falls back to the local command
  list on a remote `503`; a query with no Agent stays local); `scoped` rows are reached only
  through `user-scoped` (and a peer relay) with the expected Agent checked
  centrally; `local` rows are host-only user reads. The Agent's number is
  resolved in the host before the row runs; hidden workers resolve like any
  Agent. The Browser HTTP session or bearer authenticates the user
  principal, while agents, schedule processes, detached shells and external
  MCP callers have no user binding path. Status, usage, balances and host
  schedules are rows of the same table. Agent rows expose only UUID, alias and
  label; no harness kind is exposed to peers.
- A running schedule process sends a message to any cluster agent by UUID or alias,
  as `machine-schedule:<node>`, or as the owner when the schedule is an agent's; the key then
  names the schedule. Only the process the engine lists as the run's
  current slot is admitted; an ordinary agent socket caller is refused, and the
  operation is not exposed over /mcp. An unknown target is `unknown_alias`. The
  client puts a random operation key on each send and repeats it when the reply
  is lost, so the message is delivered once. Delivery goes through the host
  schedule sink; send is unavailable without a sink. A machine
  schedule's SDK calls fail by name for agent-only and schedule read operations
  (`meiva.agents.list_agents`, `meiva.schedules.list`/`get`) instead of dialing
  the schedule socket. The script of an agent's schedule calls them as its owner, while its run
  lasts and the owner is on this host.

## Tests

`tests/` drives the service against a temporary host.db (`service_fixture.py`)
and the socket routes over a real Unix socket, with a child interpreter calling
`meiva.schedules` as a launched agent would (`child_schedules.py`). The direct
service tests cover peer status, last message and machine reads; the bridge and
external MCP tests drive the same operation table through authenticated `/mcp`
calls and verify the generated descriptors. The SDK authority and socket tests
drive the peer-read, peer-effect, self/UI and schedule-process rows through the
real socket with a running schedule slot and a bridge-mounted service; the
lifecycle/shell principal, missing-hook and self-timeline cases run against a real
`HostSDKServer` with a
bridge-mounted `LifecycleAccess` in `tests/integration/host_sdk/test_sdk_process_lifetime.py`;
the real `HostShells` error, completion-token and PTY-backed shell cases run in
`tests/integration/host_sdk/test_host_shells.py`. The peer
socket, bridge and direct service tests cover the strict contracts, remote status/spawn/interrupt calls and exact result keys.
The external-MCP bridge and interactions tests cover the self/UI family through
authenticated `/mcp`: cloud and paired-client success, strict output
schemas, header disagreement, unknown caller and ordinary-agent refusal, plus
the SDK agent/schedule-process refusals. `tests/test_user_bindings.py`
covers the user rows' strict contracts, unique action/route composition and
per-principal refusal for agent, schedule-process, detached-shell and external
MCP callers before request validation, plus the user session gate;
`tests/test_user_steps.py` covers a user route's scope and placement
refusals and the mounted schedule routes; `tests/peer/test_peer_listener_auth.py`
covers the mounted status, balances, usage and attention routes through a
wired `UserAccess`, including malformed-body and JSON-equivalent-body
behavior; and the peer/browser tests drive the mounted user routes and
relays end to end.
