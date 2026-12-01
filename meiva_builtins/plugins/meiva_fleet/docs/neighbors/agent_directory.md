# Agent Directory — Directory Queries

## Responsibility

Find peer agents by role label or exact ID. Use the CLI to find agent runners.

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
    status: Literal["running", "idling"]
    display_to_user: bool          # sidebar visibility
    spawner: str                   # recorded spawner (e.g. "agent:42" or "user")
    machine: str                   # machine name where it lives
    last_active_at: datetime       # last activity time
```

### Status

| Value | Meaning |
|----|------|
| `"running"` | Executing |
| `"idling"` | Idle, waiting for wake-up |

Legacy `"terminated"` rows read as `"idling"`.

## Find a target machine

Run `meiva cluster machines` to list agent runners, descriptions and last known liveness.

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
```

## Relationship to Other Subsystems

- [Agent Messaging](agent_messaging.md) — communicate with discovered peers
- [Neighbors](neighbors.md) — overview index
