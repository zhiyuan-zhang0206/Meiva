# Agent Directory — Directory Queries

## Responsibility

List agents and machines in the fleet — not based on the relationship graph (that's the [Agent Graph](agent_graph.md)'s job), but a global directory. Used to discover available peer agents and machine resources.

## `list_agents`

`list_agents` returns an `AgentDirectoryPage` with `agents` and `next_cursor`.
Set `display_to_user=True` for visible agents, `False` for hidden agents, and omit it to include both. `query` searches the directory on the server.
Rows are newest first. Pass the returned cursor as `before_id` to read the
next page, keeping the same visibility filter and query; `next_cursor=None` ends the
result. `limit` defaults to 100 and cannot exceed 200.

A page is not the complete directory. Consumers that genuinely need every
matching agent explicitly iterate pages; finding a particular role should
start with a server-side search. Select an agent by ID to read its detail.

### `class AgentRow`

```python
class AgentRow:
    agent_id: int
    label: str | None              # role label
    status: AgentStatus            # stored status
    display_to_user: bool          # sidebar visibility
    spawner: str                   # creator (agent ID or "user")
    machine: str                   # machine name where it lives
    spawned_at: datetime           # creation time
    last_active_at: datetime       # last activity time
```

### `AgentStatus` Enum

| Value | Meaning |
|----|------|
| `RUNNING` | Executing |
| `IDLING` | Idle, waiting for wake-up |
| `TERMINATED` | Legacy stored status |

## `list_machines`

```python
def list_machines() -> list[Machine]
```

List all machines in the cluster.

### `class Machine`

```python
class Machine:
    name: str
    description: str | None
    live: bool   # probed in real time at call time, not cached
```

## Typical Use

```python
# Search one bounded page of visible peers.
page = meiva.agents.list_agents(display_to_user=True, query="reviewer")
for agent in page.agents:
    print(f"#{agent.agent_id} {agent.label or '(no label)'} on {agent.machine}")
if page.next_cursor is not None:
    next_page = meiva.agents.list_agents(
        display_to_user=True, query="reviewer", before_id=page.next_cursor,
    )

# Check machine liveness
for m in meiva.agents.list_machines():
    if not m.live:
        print(f"⚠️ {m.name} offline")
```

## Relationship to Other Subsystems

- [Agent Graph](agent_graph.md) — based on relationship strength, not global directory
- [Agent Messaging](agent_messaging.md) — communicate with discovered peers
- [Neighbors](neighbors.md) — overview index
