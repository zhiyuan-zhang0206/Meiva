# Find the run — conversation content

Loki answers "what happened"; the agent's own record answers "what was actually said".
Come here when you need the messages themselves, or an agent's own history.

## Read the timeline

```bash
meiva agents timeline <agent_id> --limit 50
```

This reads one page of the agent's recent conversation. Pass the returned `next_after_id` as
`--after-id` to read the next page. Content availability depends on the machine holding the
agent's record.

## Where the data lives

Each agent's state is in its own SQLite database on the host that runs it:
`~/.meiva/host/state/agents/<uuid>/agent.db`. The host's own state is `state/host.db` and its
node configuration is `~/.meiva/host/host.json`. Go through `meiva agents` rather than reading
these files by hand; the schema is code, not documentation.

## Pair it with a trace

Spans are metadata-only ([spans](spans.md)). Take the `trace_id` and time window from Loki
([event-stream](event-stream.md)), then match them against the timeline page for the same
window.
