# Agent Lifecycle

An agent has a durable identity and one runtime status: `running` during an
admitted turn, and `idling` between turns. Visibility is stored separately
as `display_to_user`. An accepted message can wake the same agent on its home
runner with its conversation intact.

Restart and harness switch are durable inbox commands applied under the
admitted runtime's owner lock. The host settles the turn and releases its
generation at the turn boundary. Interrupt requests the active turn to stop.
The CLI's `meiva agents release` drains the agent's owned resources and keeps
the agent available for future work.

A fatal turn returns to `idling` and retains its fatal timestamp. Historical
`terminated` rows read as idle and hidden. Previously recorded lifecycle
events remain visible in the transcript.

## Related contracts

- [Hosted Runtime Admission](../startup/docs/admission.md) covers ownership fencing.
- [Agent Sessions](sessions.md) covers persistent shell resources.
- [Agent-host graceful exit](../../services/agent_runner/agent_host/lifecycle/docs/graceful-exit.md) covers cluster stop and restart.
