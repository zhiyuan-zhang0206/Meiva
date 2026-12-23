# Interrupting a turn

For a Meiva Harness turn the host writes one interrupt frame. Inside the harness process the local stop
authority turns it into a stop request for the current turn and assigns the deadline. The node unwinds,
then the process records the stop outcome in the Meiva Harness checkpoint seal. A stop request names its
turn; a request for another turn, a duplicate command and a second active stop are refused.

A claimed `lifecycle_interrupt` system note that is passive is taken into the history without a model
call (`quiet_notes` in `_decide.py`): claim returns to claim with `halted`.

Node-level discard semantics differ, and deliberately so:

- **llm_node** discards the partial generation whole — nothing was committed, so
  there is nothing worth keeping.
- **exec_node** keeps partial stdout/stderr when its watcher fires and attributes the tool result to
  the first effective stop: `[cancelled by user]` for a user's interrupt,
  `[cancelled by system]` for a stop from another source. The watcher retains that
  attribution through subprocess cleanup; a later inbound cannot relabel it.
  Existing side effects are not undone or replayed.

## A host stop ends the turn, and a note resumes the work

The Meiva Harness has no restart of its own. When the host stops, it closes the harness process, which
ends the turn as any stop does. The host then queues one System Note for the turn it cut short, and
the next host delivers it as ordinary input. The rule is the same for every harness and for a hard
kill. See
[What the agent host does on SIGTERM](../../../../docs/conventions/operations/graceful-maintenance.md#what-the-agent-host-does-on-sigterm)
and [the decision](../../../../docs/decisions/runtime/processes/2026-12-23-every-stop-leaves-one-note.md).

The watcher polls the turn's stop authority every `INTERRUPT_POLL_S`
(`base/native_process/stop_timing.py`). That cadence and the five-second exit bound are the defaults of
`subscribe_interrupt(..., poll_s=, exit_timeout_s=)`; the nodes call it with those defaults,
and the package's own tests pass small values. An interrupted node returns `halted`.
