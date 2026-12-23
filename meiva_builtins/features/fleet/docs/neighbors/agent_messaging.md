# Agent Messaging — Communication

## Responsibility

Two paths for direct agent-to-agent communication: `send_message` pushes a message to a peer, `get_last_message` pulls a peer's last output. Mechanically there is no relay chain — any agent can directly contact any other agent (reporting to humans has a separate direction discipline: progress/conclusions roll up to the delegator, see the fleet skill's communication dichotomy).

## `send_message`

```python
def send_message(
    agent_id: int | UUID | str,
    content: str,
    *,
    operation_key: str | None = None,
    delivery: Literal["steer", "queue"] | None = None,
) -> None
```

### Semantics

- **Delivery** — accepts the message and wakes the target if idle. The call returns without waiting for a reply.
- **Steer or queue** — every send is appended to the peer's pending queue in arrival order. `delivery="steer"` (the default) also asks a running turn to take all pending messages together at its next tool-call boundary; `delivery="queue"` only enqueues for the next steer or turn end. An idle peer starts one turn with its pending queue either way.
- Address any peer by UUID or numeric alias. The runtime supplies an operation key; pass your own to retry one send across calls.

### Typical Use

```python
# Delegate a task to a peer
meiva.agents.send_message(peer_id, "Please check the waitlist and report back.", operation_key=delegation_key)

# Report results to delegator
meiva.agents.send_message(delegator_id, "Task complete, report at /path/to/report.md", operation_key=report_key)
```

## `get_last_message`

```python
def get_last_message(agent_id: int | UUID | str) -> AgentMessageRow
```

### Semantics

- Returns the peer's `uuid`, `alias`, and `label` along with its last AI output in `text`.
- `text` is `None` when no turn has produced text. Read your inbox for a reply delivered by `send_message`.
- Use `meiva.agents.get_status(agent_id).status` to see whether the peer is running,
  idling, or `"unavailable"` when its status cannot be observed.

### Typical Use

```python
# Read the peer's last AI turn text
last = meiva.agents.get_last_message(peer_id).text
if last is None:
    print("Read your inbox for any direct reply.")
else:
    print(f"peer last output: {last[:100]}")
```

## Relationship to Other Subsystems

- [Agent Directory](agent_directory.md) — find peers by label or exact ID
- [Spawn](../spawn.md) — agent work status and visibility
- [Neighbors](neighbors.md) — overview index
