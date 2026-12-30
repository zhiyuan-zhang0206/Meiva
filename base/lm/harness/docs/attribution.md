# Who a provider message belongs to

Provider records and notifications can describe a turn that the current session
did not start. An adapter needs evidence of its identity before using its output
or its ending. This keeps late notifications from one turn from changing an
adjacent turn.

- The external adapters' shared `_claim(origin_id)` matches a message to the
  active ticket when the provider names that ticket's turn or supplies no turn
  ID. Codex also looks up turns the app server announced on its own in the
  delivery ledger. See [Codex attribution](../codex/docs/attribution.md).
- A provider-started turn with a known boundary gets its own `TurnStarted` with
  `origin=HARNESS`. Its output and completion belong to that turn. A terminal
  notification naming an unknown Codex turn leaves the live turn untouched.
  The Host reads durable output from the provider record.
- `TurnFaulted` describes a failure scoped to its `turn_id`. `SessionFailed`
  describes a failure of the session. The Host uses the former to settle the
  identified turn and the latter to retire the session.

The Host reads one `events()` stream per session. Starting another turn leaves
queued events on that stream. The reader attributes events by their turn IDs
and stops observing a reader when its session is replaced.
