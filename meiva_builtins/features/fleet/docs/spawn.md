# Spawn — Agent Lifecycle Management

## Responsibility

The core SDK owns agent creation, messaging, visibility, interrupt and restart.
The fleet feature supplies coordination guidance.

## API

### `meiva.agents.spawn(prompt=None, machine=None, config_overlay=None, *, label, display_to_user=False) -> SpawnedAgent`

Creates a new agent and returns `SpawnedAgent(uuid, alias)`. The `uuid` is its identity. The
`alias` is the small number people use to name it, or `None` while it has none: an agent shown in
the sidebar gets one by itself (at once when the fleet is this one host, otherwise as soon as
every host answers), and a hidden agent only when it calls `meiva.self.claim_alias()`.

| Parameter | Description |
|------|------|
| `prompt` | First message; omit = agent idle after creation |
| `machine` | Target machine; omit = current machine (`meiva.self.MACHINE_SPEC.name`) |
| `config_overlay` | Per-field config override, e.g. `{"llm_model": "...", "reasoning_effort": "..."}` (fresh spawn requires a model; give the supported effort when applicable); its `harness` key picks the runtime loop (the parent harness, or `"meiva"` for a non-agent caller, when omitted), the same key `restart` uses to switch it |
| `label` | Required non-empty printable name (up to 256 characters) for the agent's initial role |
| `display_to_user` | Whether the new agent appears in the sidebar |

### `meiva.agents.interrupt(agent_id: int | UUID | str, message: str, *, operation_key: str | None = None) -> bool`

Interrupt the agent's running turn and tell it why. `message` is required. The agent is first told its turn was
interrupted by you and then receives `message` as a chat from you, so it reads your reason before anything else.
Returns `True` if a running turn was interrupted. Otherwise, the message is queued for the peer and the call returns `False`.
Background work and shell sessions continue independently.

## Work and visibility

Agents move between working and idle. Workers report results and end the turn.
`send_message` wakes an idle peer with follow-up.

## Typical Usage Patterns

### Parallel Decomposition

```python
# Break down a large task into independent subtasks, spawn a worker for each
worker_ids = []
for task in sub_tasks:
    worker = meiva.agents.spawn(
        prompt=task,
        config_overlay={"llm_model": "claude-sonnet-4-5", "reasoning_effort": "high"},
        label=f"worker-{task.topic}",
    )
    worker_ids.append(worker.uuid)

# Then idle, waiting for each worker to report results via send_message
```

## Relationship with Other Subsystems

- [Neighbors — Inter-Agent Communication and Discovery](neighbors/neighbors.md) — spawn and messaging establish ties
- [meiva.self](../../../../meiva/self/README.md) — how an agent learns its own label
- [meiva_fleet — Fleet Overview](meiva_fleet.md) — Overview
