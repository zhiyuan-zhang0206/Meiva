# meiva.agents — Agent Interop

## What it is

`meiva.agents` provides inter-agent communication capabilities — spawn new agents, send messages, query status, manage lifecycle. This is the infrastructure for fleet mode.

Agents move between working and idle. Report results and end the turn when work is complete.

## Core API

### Lifecycle
- `spawn(prompt=None, fork_from=None, machine=None, config_overlay=None, label=None, display_to_user=False, operation_key=None) → int` — ask the host to start a fresh agent from your approved child profile; returns its agent ID without waiting. `prompt` is the first message (should be self-contained); `machine` defaults to self. `config_overlay` must give `llm_model` and may give `reasoning_effort` and `harness` ([Harness](harness.md)); any other key, and any `fork_from`, is refused. `label` sets the new agent's role name, which peers and the fleet view show. Use `display_to_user=True` to show a new agent in the sidebar.
- `interrupt(agent_id, message) → bool` — interrupt the agent's running turn and tell it why: it is told its turn was interrupted by you, then receives the required `message` as a chat from you. Returns `True` when a running turn was interrupted or `False` when the agent was already idling (the message is delivered either way). Use it to make an agent that is busy in a long command read your message now; background work is not stopped.

### Visibility

  Human contact may make the agent visible again.
- Operators reclaim resources with a release. The agent keeps its conversation and workspace.

### Communication
- `send_message(agent_id, content)` — send a message to a peer agent and wake it if idle. The call returns without waiting for a reply.
- Slash commands: send `/name <command>` as the message text to invoke a command the peer accepts. One message may invoke several (`/a … /b …`) — the receiver expands the whole chain in order inside that single message. Every command expands the same way; no combination is special-cased or refused.
- `get_last_message(agent_id) → str | None` — read the last AI message text from the agent (None if none).

### Discovery
- `list_agents(*, display_to_user=None, query="", before_id=None, limit=100) → AgentDirectoryPage` — read one newest-first page, at most 200 rows; search by label substring or exact ID. `display_to_user=True` returns visible agents, `False` returns hidden agents, and `None` returns both. Continue with `next_cursor` and the same filters; no implicit traversal.
- `get_status(agent_id) → Literal["running", "idling"]` — current status read directly by ID, independent of directory pages.
Use `AgentRow.spawner` for the recorded spawner (`agent:<id>` for agent spawns).

### Host runtime

Host Agent tools use the same numeric IDs, directory filters and result
types. A regular Agent's page has `scope="configured"` and reports
`uncovered_legacy_count` for signed historical numbers outside its
collaboration roster. A status or last-message error can indicate an unavailable peer.
`get_last_message` returns the latest verified committed reply on the Host
runtime. When using `interrupt` across an uncertain response, retain the same
`operation_key` to confirm the original stop and reason. See the
[Host collaboration contract](../../../services/agent_runner/agent_host/lifecycle/docs/host-local.md#agent-collaboration).

### Data Types
- `AgentDirectoryPage`: agents (`list[AgentRow]`), next_cursor (exclusive ID cursor, or None at the end)
- `AgentRow`: agent_id, label, status, machine, spawner, last_active_at, display_to_user
  Relative-age display: [Agent and open-task relative ages](relative-age.md).
  Status is `"running"` or `"idling"`. Legacy `"terminated"` rows read as `"idling"`. The Gateway API and CLI JSON carry the full operator metadata.

## Key Dependencies
- [Agent State](../../../agent/docs/state.md) — agent state storage
- [Agent Lifecycle](../../../agent/docs/lifecycle.md) — process lifecycle

## Notes

A creation is keyed by its `operation_key`: the host returns the original child for a repeated key instead of creating a twin. Forks are refused; the host creates fresh agents only. See [Keyed agent creation](strong-creation.md).

**Harness.** Spawn selects the initial runtime loop. Restart can switch it. A message wakes an idle agent on its current harness. Details, value set and the local availability probe:
[Harness](harness.md). The column contract is
[agent harness identity](../../../base/agents/docs/harness/harness.md).

Launch recovery for an accepted agent is handled by the host.
