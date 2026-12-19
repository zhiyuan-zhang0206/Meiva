# Agent Directory — Directory Queries

## Responsibility

Find peer agents by role label, numeric alias, or UUID.

## `list_agents`

`list_agents` returns an `AgentDirectoryPage` with `agents` and `next_cursor`.
Set `display_to_user=True` for visible agents, `False` for hidden agents, and omit it to include both. `query` searches the directory on the server.
Rows are ordered by descending alias. Pass the returned cursor as `before_alias` to read the
next page, keeping the same visibility filter and query; `next_cursor=None` ends the
result. `limit` defaults to 100 and cannot exceed 200.

A page is not the complete directory. Consumers that genuinely need every
matching agent explicitly iterate pages; finding a particular role should
start with a server-side search. Use the UUID or alias to address the agent.

### `class AgentRow`

```python
class AgentRow:
    uuid: str
    alias: int | None
    label: str | None
```

### Status

`meiva.agents.get_status(agent_id)` takes a UUID or alias and adds `status` to the peer row.

| Value | Meaning |
|----|------|
| `"running"` | Executing |
| `"idling"` | Idle, waiting for wake-up |
| `"unavailable"` | Live status could not be observed |

An attached Antigravity home answers a status or detail read with one bounded
`GetCascadeTrajectory` read at read time; failure or timeout reports
`"unavailable"`.

## Typical Use

```python
# Search one bounded page of visible peers.
page = meiva.agents.list_agents(display_to_user=True, query="reviewer")
for agent in page.agents:
    print(agent.uuid, agent.alias, agent.label)
if page.next_cursor is not None:
    next_page = meiva.agents.list_agents(
        display_to_user=True, query="reviewer", before_alias=page.next_cursor,
    )
```

## Relationship to Other Subsystems

- [Agent Messaging](agent_messaging.md) — communicate with discovered peers
- [Neighbors](neighbors.md) — overview index
