# A restart verifies the session it resumes

## Context

At boot the Host refuses an Agent whose last completed turn is missing from its provider record.
For an Agent that had switched harness, two places chose that turn differently: the runtime store
took the harness of the latest turn of any status, the verifier took the latest completed turn.
After a switch whose first turn is interrupted they disagree, and the Agent is refused at every
start with "configured harness conflicts with the completed provider turn".

The earlier rule verified the last completed turn against whichever provider produced it, separately
from the harness the next turn uses.

## Decision

Boot verifies the harness the Agent's next session opens on, read from its saved choice. An Agent
that has switched is checked against the latest completed turn of that harness only; with none,
there is nothing to verify. An Agent that never switched is checked against its latest completed
turn on any harness, and a turn from another harness is refused.

## Alternatives rejected

- **Select the completed turn in both places.** It removes the disagreement, but still ties the start
  to a harness the Agent has left: a deleted record keeps the Agent down, and a removed executable
  can fail the whole Host while it loads the saved choices.
- **Filter by harness for every Agent.** The conflict check could then never fire, so an Agent whose
  configured harness was changed without a switch would start.

## Consequences

- A missing record on a harness the Agent left no longer blocks its start.
- Returning to a harness verifies that harness's own last completed turn, so a record lost in the
  meantime is refused at boot, as for an Agent that never switched.

When the record itself is read has changed since: [a start does not wait for Agents](2026-12-23-a-start-does-not-wait-for-agents.md).
