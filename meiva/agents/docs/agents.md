# meiva.agents — Agent Interop

## What it is

`meiva.agents` provides inter-agent communication capabilities — spawn new agents, send messages, query status, manage lifecycle. This is the infrastructure for fleet mode.

Agents report summary liveness as `working`, `active`, `idle`, or `unavailable`
([canonical liveness vocabulary](../../../docs/conventions/architecture/vocabulary.md#agent-liveness-and-descendant-vocabulary)).
Report results and end the turn when work is complete.

## Core API

### Lifecycle
- `spawn(prompt=None, machine=None, config_overlay=None, label=None, display_to_user=False, fork_from=None) → SpawnedAgent` — ask the host to start a fresh agent from your approved child profile, or fork an agent when `fork_from` names a numeric alias or UUID; returns `SpawnedAgent(uuid, alias)` without waiting (`alias` is None until the agent has one). `prompt` is the first message (should be self-contained); `machine` defaults to self. For fresh spawns, `config_overlay` must give `llm_model` and may give `reasoning_effort` and `harness` ([Harness](harness.md)); any other key is refused, and `label` is required. For forks, `machine`, `label`, and `config_overlay` are optional (omitted values inherit from the source; a differing `machine` or `harness` fails fast; an idle source forks immediately while a running source schedules the fork for the next idle turn boundary). Use `display_to_user=True` to show a new agent in the sidebar.
- `interrupt(agent_id, message) → bool` — interrupt the agent's running turn and tell it why: it is told its turn was interrupted by you, then receives the required `message` as a chat from you. Returns `True` when a foreground turn was interrupted or `False` when no foreground turn was running (the message is delivered either way). Use it to make an agent that is busy in a long command read your message now; background work is not stopped.

### Visibility

  Human contact may make the agent visible again.
- Users reclaim resources with a release. The agent keeps its conversation and workspace.

### Communication
- `send_message(agent_id, content, *, operation_key=None, delivery=None)` — send a message to a peer agent and wake it if idle. The call returns once the message is in the peer's inbox, without waiting for a reply, and raises otherwise; nothing is sent later. Every send is appended to the peer's pending queue in arrival order: `delivery` is `"steer"` (the default) to also ask a running turn to take all pending messages together at its next tool-call boundary, or `"queue"` to only enqueue for the next steer or turn end; an idle peer starts one turn with its pending queue either way. When `operation_key` is omitted, the runtime supplies one; pass the same key to retry one send across calls.
- Slash commands: send `/name <command>` as the message text to invoke a command the peer accepts. One message may invoke several (`/a … /b …`) — the receiver expands the whole chain in order inside that single message. Every command expands the same way; no combination is special-cased or refused.
- `get_last_message(agent_id) → AgentMessageRow` — returns the peer row and its most recent text, if any.

### Discovery
- Directory rows use `uuid`, `alias`, and `label` for every peer.
- `list_agents(*, display_to_user=None, query="", cursor=None, limit=100) → AgentDirectoryPage` — read one page, most recently active first, at most 200 rows; search by label substring or exact alias or UUID. `display_to_user=True` returns the agents the user sees, `False` returns hidden agents, and `None` returns both. Pass `next_cursor` as `cursor` with the same filters to continue; no implicit traversal.
- `get_status(agent_id) → AgentStatusRow` — returns the peer row and its current status by alias or UUID. `status` stays `"running"`, `"idling"`, or `"unavailable"` for foreground turn execution until callers migrate; optional `working`, `active`, and `liveness` (`"working"`, `"active"`, `"idle"`, or `"unavailable"`) expose the canonical orthogonal liveness axes. A Cloud Personal Agent is always `"unavailable"`; `last_seen_at` is when it last called Meiva as itself. `unavailable_hosts`, present only when not empty, lists Hosts that did not answer, so a descendant running there is not counted.

### Host runtime

Host Agent tools accept numeric aliases for peer lookup. The collaboration
directory can also be searched by UUID or label. A status or last-message
error can indicate an unavailable peer.
`get_last_message` returns the latest verified committed reply on the Host
runtime. When using `interrupt` across an uncertain response, retain the same
`operation_key` to confirm the original stop and reason.

### Data Types
- `AgentDirectoryPage`: agents (`list[AgentRow]`), next_cursor (exclusive alias cursor or None), and unavailable_hosts (sorted Host IDs absent from this snapshot). A cursor skips all rows with that alias and all rows with a null alias
- `AgentRow` exposes the peer UUID, alias, and label.
  Summary liveness status uses `"working"`, `"active"`, `"idle"`, or `"unavailable"`
  (invariants: `working => active`, `active => NOT idle`; `"unavailable"` is never
  collapsed to `"idle"`). `"idling"` and `"online"` are retired from summary liveness;
  internal `agent.db` lease ownership statuses (`running`, `idling`, `restarting`,
  `hibernating` per the [2026-08-22 ADR](../../../docs/decisions/agents/lifecycle/2026-08-22-agent-status-model.md))
  are a separate process-lifecycle axis. Legacy `"terminated"` rows read as `"idle"`
  (current runtime wires transition from `"running"`/`"idling"` to the canonical summary
  vocabulary in follow-up changes). The HTTP API and CLI JSON carry the full user
  metadata.

## Key Dependencies
- [Agent State](../../../meiva_harness/agent/docs/state.md) — agent state storage
- [Agent Lifecycle](../../../meiva_harness/agent/docs/lifecycle.md) — process lifecycle

## Notes

A creation is not keyed: retrying after an uncertain response can create a second agent, which the user removes. Forking runs immediately when the source is idle or schedules in FIFO order at the next idle turn boundary (after projection completes, before any waiting `configure`/switch and before claiming the next input). It stays on the source agent's host and harness and creates an independent session for all four harnesses (`meiva`, `claude_code`, `codex`, `antigravity`). `meiva` and `claude_code` snapshot state immediately at the fork point; `codex` and `antigravity` invoke provider fork (`thread/fork`, `session/fork`) when the child first opens its session.

**Harness.** Spawn selects the initial runtime loop. Restart can switch it. A message wakes an idle agent on its current harness. Details, value set and the local availability probe:
[Harness](harness.md). The column contract is
[agent harness identity](../../../meiva_meta_harness/docs/agents/harness/harness.md).

Launch recovery for an accepted agent is handled by the host.
