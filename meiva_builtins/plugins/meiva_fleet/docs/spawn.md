# Spawn — Agent Lifecycle Management

## Responsibility

The core SDK owns agent creation, messaging, visibility, interrupt and restart.
The fleet plugin supplies coordination guidance.

## API

### `meiva.agents.spawn(prompt=None, fork_from=None, machine=None, config_overlay=None, label=None, display_to_user=False) -> int`

Creates a new agent, returns its agent_id.

| Parameter | Description |
|------|------|
| `prompt` | First message; omit = agent idle after creation |
| `fork_from` | Copy that agent's conversation state to the new agent |
| `machine` | Target machine; omit = current machine (`meiva.self.MACHINE_SPEC.name`) |
| `config_overlay` | Per-field config override, e.g. `{"llm_model": "...", "reasoning_effort": "..."}` (a model and its effort are named together; omit both to inherit the spawning agent's, and a fork inherits its source's); its `harness` key picks the runtime loop (`"meiva"` default, `"claude_code"`, `"codex"`, `"antigravity"`), the same key `restart` uses to switch it |
| `label` | Initial role/name; omit = auto-named |
| `display_to_user` | Whether the new agent appears in the sidebar |

### `meiva.agents.fork_from` (parameter of spawn, not a standalone function)

`fork_from` is a parameter of `spawn`, not a standalone function. Pass the id of an existing agent, and the new agent will copy its full conversation state — suitable for splitting work: after the parent agent accumulates context, fork a child agent to continue a specific subtask.

### `meiva agents restart <id> --message <reason>`

Restart the agent under the same ID. For a self restart, add `--source agent:<id> --at-turn-end` and end the current turn after acceptance.

### `meiva.agents.interrupt(agent_id: int, message: str) -> Literal["interrupted", "not_running"]`

Interrupt the agent's running turn and tell it why. `message` is required. The agent is first told its turn was
interrupted by you and then receives `message` as a chat from you, so it reads your reason before anything else.
`interrupted` means a turn was running; `not_running` means there was none (the message is then delivered like
`send_message`). Background work and shell sessions continue independently.

## Work and visibility

Agents move between working and idle. Workers report results and end the turn.
`send_message` wakes an idle peer with follow-up. Set sidebar visibility with
`meiva agents hide <id>` and `meiva agents unhide <id>`. Operators can reclaim runtime resources with
`meiva agents release <id> [--hide]`.

## Typical Usage Patterns

### Parallel Decomposition

```python
# Break down a large task into independent subtasks, spawn a worker for each
worker_ids = []
for task in sub_tasks:
    wid = meiva.agents.spawn(
        prompt=task,
        config_overlay={"llm_model": "claude-sonnet-4-5", "reasoning_effort": "high"},
        label=f"worker-{task.topic}",
    )
    worker_ids.append(wid)

# Then idle, waiting for each worker to report results via send_message
```

### Fork Pattern

```python
# Current agent has accumulated context, fork a child agent to handle a specific direction
child_id = meiva.agents.spawn(
    prompt="Continue analyzing this lead...",
    fork_from=meiva.self.AGENT_ID,
    label="Lead Analyst",
)
```

## Relationship with Other Subsystems

- [Neighbors — Inter-Agent Communication and Discovery](neighbors/neighbors.md) — spawn, fork and messaging establish ties
- [meiva.self](../../../../meiva/self/README.md) — `set_label` changes the label after spawn
- [meiva_fleet — Fleet Plugin Overview](meiva_fleet.md) — Overview
