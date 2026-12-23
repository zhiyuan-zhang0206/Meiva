# Graph node names and agent state schema

This package holds the graph's node names (`nodes.py`), the state channels the
graph nests under the agent state (`state_channels.py`) and the builder of the
`meiva.state.<plugin>` namespace from the fields each plugin declares
(`state_schema.py`). The agent graph (`meiva_harness/agent/nodes.py`, `meiva_harness/agent/state.py`,
`meiva_harness/agent/state_channels.py`) imports them from here.

The package name is historical: it once also held the external attachment
kernel, which was deleted with the harness registration attach flow.
