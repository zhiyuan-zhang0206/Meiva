# Agent Directory — Directory Queries

## Responsibility

Find peer agents by role label, numeric alias, or UUID.

## `list_agents`

`list_agents` returns an `AgentDirectoryPage` with `agents` and `next_cursor`.
Set `display_to_user=True` for the agents the user sees, `False` for hidden agents, and omit it to include both. The user's own Hide or Unhide decides; until there is one, the value the agent was born with does. `query` searches the directory on the server.
Rows are ordered by last activity, most recent first, with the UUID as the tie breaker; an agent with no recorded activity counts from its birth, as does one whose record cannot be read (the host logs a warning). Numbers do not order anything. Pass the returned opaque cursor as `cursor` to read the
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
`"unavailable"`. A Cloud Personal Agent (Claude Duet, ChatGPT) is always `"unavailable"`;
its row adds `last_seen_at`, when it last called Meiva as itself.

## Typical Use

```python
# Search one bounded page of visible peers.
page = meiva.agents.list_agents(display_to_user=True, query="reviewer")
for agent in page.agents:
    print(agent.uuid, agent.alias, agent.label)
if page.next_cursor is not None:
    next_page = meiva.agents.list_agents(
        display_to_user=True, query="reviewer", cursor=page.next_cursor,
    )
```

## Relationship to Other Subsystems

- [Agent Messaging](agent_messaging.md) — communicate with discovered peers
- [Neighbors](neighbors.md) — overview index
