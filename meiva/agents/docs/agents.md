# meiva.agents — Agent Interop

## What it is

`meiva.agents` provides inter-agent communication capabilities — spawn new agents, send messages, query status, manage lifecycle. This is the infrastructure for fleet mode.

Agents move between working and idle. Report results and end the turn when work is complete.

## Core API

### Lifecycle
- `spawn(prompt=None, fork_from=None, machine=None, config_overlay=None, label=None, display_to_user=False) → int` — start a new agent, returns agent ID, non-blocking. `prompt` is the first message (should be self-contained); `fork_from` copies the parent agent's conversation state as of the call — a fork taken while that agent is inside a tool call carries the call without its result, and the new agent sees it as already interrupted rather than still running; `machine` defaults to self. `config_overlay` carries per-agent model selection and settings overrides. Its `harness` key selects the initial runtime loop ([Harness](harness.md)), the same key `restart` uses to switch it. `config_overlay={"eval_isolation": true}` starts an eval-isolated agent; `eval_network_allowlist` can explicitly retain `web` or `understand`, while `mcps` and `ui` have no allowlist. A fresh spawn requires an explicit `llm_model` in the overlay. Give its supported `reasoning_effort` when applicable. A fork keeps its source model and effort. Unspecified skills and prompt shaping are frozen from the cluster config at birth. `label` sets the new agent's role name, which peers and the fleet view show. Use `display_to_user=True` to show a new agent in the sidebar.
- `interrupt(agent_id, message) → bool` — interrupt the agent's running turn and tell it why: it is told its turn was interrupted by you, then receives the required `message` as a chat from you. Returns `True` when a running turn was interrupted or `False` when the agent was already idling (the message is delivered either way). Use it to make an agent that is busy in a long command read your message now; background work is not stopped.

### Visibility

  Human contact may make the agent visible again.
- Operators reclaim resources with `meiva agents release <id> [--hide]`. The agent keeps its conversation and workspace.

### Communication
- `send_message(agent_id, content)` — send a message to a peer agent and wake it if idle. The call returns without waiting for a reply.
- Slash commands: send `/name <command>` as the message text to invoke a command the peer accepts. One message may invoke several (`/a … /b …`) — the receiver expands the whole chain in order inside that single message. Every command expands the same way; no combination is special-cased or refused.
- `get_last_message(agent_id) → str | None` — read the last AI message text from the agent (None if none).

### Discovery
- `list_agents(*, display_to_user=None, query="", before_id=None, limit=100) → AgentDirectoryPage` — read one newest-first page, at most 200 rows; search by label substring or exact ID. `display_to_user=True` returns visible agents, `False` returns hidden agents, and `None` returns both. Continue with `next_cursor` and the same filters; no implicit traversal.
- `get_status(agent_id) → Literal["running", "idling"]` — current status read directly by ID, independent of directory pages.
Use `AgentRow.spawner` for the recorded spawner (`agent:<id>` for agent spawns).
The [gateway relationship endpoint](../../../gateway/inspect/docs/inspect.md)
provides the birth chain and ranked ties.

### Owner runtime

Owner Agent tools use the same numeric IDs, directory filters and result
types. A regular Agent's page has `scope="configured"` and reports
`uncovered_legacy_count` for signed historical numbers outside its
collaboration roster. A status or last-message error can indicate an unavailable peer.
`get_last_message` returns the latest verified committed reply on the Owner
runtime. When using `interrupt` across an uncertain response, retain the same
`operation_key` to confirm the original stop and reason. See the
[Owner collaboration contract](../../../services/agent_runner/agent_host/lifecycle/docs/owner-local.md#agent-collaboration).

### Data Types
- `AgentDirectoryPage`: agents (`list[AgentRow]`), next_cursor (exclusive ID cursor, or None at the end)
- `AgentRow`: agent_id, label, status, machine, spawner, last_active_at, display_to_user
  Relative-age display: [Agent and open-task relative ages](relative-age.md).
  Status is `"running"` or `"idling"`. Legacy `"terminated"` rows read as `"idling"`. The Gateway API and CLI JSON carry the full operator metadata.

## Key Dependencies
- [Agent State](../../../agent/docs/state.md) — agent state storage
- [Agent Lifecycle](../../../agent/docs/lifecycle.md) — process lifecycle
- [Gateway & CLI](../../../gateway/docs/gateway-cli.md) — gateway is the actual entry point for agent spawn

## Notes

The runtime assigns each creation or fork an operation UID and reuses it when replaying the original execution. All SDK calls use the fixed keyed admission path. A fork pins its original source and commits its first prompt once. Replay returns the committed child before inspecting later source state. See [Keyed agent creation](strong-creation.md). Ambiguous transport outcomes are retried automatically under the same UID and replay the original birth.

**Harness.** Spawn selects the initial runtime loop. Restart can switch it. A message wakes an idle agent on its current harness. Details, value set and the local availability probe:
[Harness](harness.md). The column contract is
[agent harness identity](../../../base/agents/docs/harness/harness.md).

**Fork copy boundary.** What `fork_from` copies from the parent checkpoint and how an in-flight
tool call settles in the child: [Fork copy boundary](fork-copy-boundary.md).

Launch recovery for an accepted agent is handled by the [gateway](../../../gateway/agents/docs/launch-retry.md).

Manage restarts and sidebar visibility from the CLI with `meiva agents restart`,
`meiva agents hide`, and `meiva agents unhide`.
