# Interrupting a turn: interrupt, terminate and restart

A public interrupt (`POST /api/agents/{id}/interrupt`) first commits, in one transaction, a
`lifecycle_interrupt` system note (who interrupted), the interrupter's message as an ordinary `chat`
inbound and, for a running Native turn with a write lease or an external harness, a control row of
`kind='interrupt'`. Only then is the turn
interrupted. The agent's first input afterwards is that note and message, in id order, so it learns
who interrupted it and why before anything else (a heartbeat can only come later). See
[the decision](../../../docs/decisions/agents/graph/2026-11-12-interrupt-carries-a-message.md).

For a leased Native turn the delivery transaction records the target generation, write lease and
admission time alongside the trusted source. The Host's foreground stop path claims the command for
its current graph invocation and assigns the deadline. The node unwinds, then the Host records the
stop outcome with the Native checkpoint seal. A stop accepted during an old admission cannot affect
the next admission. A Native turn running on a Host without a write lease uses the compatibility
path described in [Hosted Turn Cancel](../exec/docs/hosted-turn-cancel.md).

For a running external harness the control row is the interrupt. The foreground watcher asks the
adapter to interrupt while it keeps reading the session. The harness's terminal event ends the turn, and the
invocation ends once everything it handed over is settled; an input that was not in the context when the
turn was interrupted is still delivered and becomes a new turn, as in the built-in runtime. The control row
is the last of the three, so claim consumes it only after the note and the message in front of it have been
delivered. Session shutdown remains a separate operation.

The web stop button has no text: it sends the same request without a message and as `user`. The agent
is left one passive note (`Your running turn was interrupted by user.`). Passive means it asks for no
answer: the agent is never made to run a model turn for it. It is nevertheless in the agent's history and
on the timeline as soon as the interrupt has taken effect:

- **Native.** The gateway commits the control row before the note and publishes a wake for the note
  like any inbound. The host runs a successor, whose claim takes the note into
  `state.messages` (a quiet-note batch: `quiet_notes`
  in `_decide.py`) and returns to claim with `halted`, so the agent idles again with no model call. The
  row is consumed by that claim, so the next input does not carry it a second time. If the wake or the
  host is lost before the note claim, the row stays pending and rides in the next real
  input's claim, once, as before this change. That idle invocation is a hosted turn with no model
  call, so it admits the runtime (`status` running then idling again, `last_admission_at`, two
  `status_change` events, a turn span and one concurrency slot for a few database round trips). None
  of that reads as activity: `last_active_at`, which the heartbeat idle clock reads, is written only by a completed model turn (the
  API's last-active field reads inbound rows, which the stop's note already touched), and the claim of a passive note clears no breaker
  (admission refuses a tripped breaker before the claim). It is the accepted cost of one extra
  invocation per stop.
- **External harness.** A passive note alone is never handed to the harness (a delivery would start a turn
  for it), so the control row is written ahead of the note, where claim takes it. The passive note stays
  `pending` until the next real input and rides in that input's text, which is how the CLI's context
  learns of the stop and how the note reaches the record-backed timeline once delivered.

An interrupt whose target has already ended is settled without stopping a successor. An interrupt of
an agent with no running turn writes only its optional message as ordinary chat.

Terminate remains a durable inbound. The two-second DB poll in
`agent/graph/interrupt/` (`watch_for_interrupt`, cadence `INTERRUPT_POLL_S`) observes a pending terminate row during
LLM/exec, halts and returns to claim, which routes termination to `END`. A pending restart
joins the poll after a grace, below. The external harness foreground watcher
(`InterruptScope.FOREGROUND`) reads `kind='interrupt'`. Hosted Native nodes use the current
invocation's typed stop request for interrupt, terminate and restart.

A terminate **yields to a message the death decision did not see**: a chat
co-batched with a self-initiated terminate (a legacy self-sourced inbound — the chat
arrived during the very turn the agent terminated in), a chat newer than an
external terminate (the latest intent wins, same recency rule as the
resurrect veto), or any pending inbound newer than the whole claimed batch (a
final queue recheck before the exit is committed). The vetoed terminate is a
consumed no-op: no marker, no `END`, never retried — the agent stays alive and
processes the message, so the last message is never swallowed by a racing
death.

An external harness's own terminate is the one self-initiated command that interrupts. The agent's
a legacy self-sourced terminate can arrive from a shell of the CLI, where nothing raises `LifecycleExit`, so the row would
wait for the CLI's turn to end by itself, and a turn blocked on a provider the CLI keeps retrying never
does (agent 7600, 2026-11-11: the model request after the call failed for three hours). The foreground's
lifecycle watcher (`InterruptScope.LIFECYCLE`) therefore reads the agent's own terminate once its row has
waited `RESTART_INTERRUPT_GRACE_S`: the closing words an agent writes after the call arrive within seconds,
so a normal turn ends inside the grace with nothing cut short, and one that is still running has nothing
left to say. The interrupted invocation returns to claim, which takes the terminate as for any other.
Native nodes keep excluding the agent's own row.

Node-level discard semantics differ, and deliberately so:

- **llm_node** discards the partial generation whole — nothing was committed, so
  there is nothing worth keeping.
- **exec_node** keeps partial stdout/stderr when its watcher fires and attributes the tool result to
  the first effective stop: `[cancelled by user]` for a user's interrupt or terminate,
  `[cancelled by system]` for a stop from another source, and `[interrupted by restart]`
  for a restart. The watcher retains that
  attribution through subprocess cleanup; a later inbound cannot relabel it.
  Existing side effects are not undone or replayed.
- A host cancel (`POST /cancel-turn`) cancels the turn Task
  instead, so the running exec is killed (see [Hosted Turn Cancel](../exec/docs/hosted-turn-cancel.md))
  without writing a result. The unpaired tool call then receives the synthetic
  `[interrupted: no result was recovered ...]` result (`INTERRUPTED_TOOL_RESULT`,
  `agent/hooks/repair.py`) at the next turn's history repair, and no partial output is kept.

## A restart interrupts after a grace and resumes the turn

A pending restart (never the agent's own, `source='self'`, which already ends its
exec by raising) is an interrupt too, but only once its row has waited
`RESTART_INTERRUPT_GRACE_S` (10 s, `base/native_process/stop_timing.py`) on the
database clock; `pending_interrupt_reason` reads the row's `created_at`. Most code
runs end inside the grace and the restart then takes effect at the next turn
boundary with nothing cut short. Interrupt and terminate need no grace. The watcher's
poll (`INTERRUPT_POLL_S`) bounds how soon past the grace the node notices, and the
graceful exit's drain is held above grace, poll and one unwind by the clock lattice. The
production cadence and the five-second exit bound are the defaults of
`subscribe_interrupt(..., poll_s=, exit_timeout_s=)`; the nodes call it with those defaults,
and the package's own tests pass small values against a real database.

An interrupted node returns `interrupt_halt(reason)`: `halted`, and for a restart
also `interrupted_by_restart`. That mark exists because `halted` cannot say whether
the turn is over: an agent that finished or was paused is halted, and so is a turn a
restart cut short. The claim that takes the restart (`handle_restart`) calls the
agent idle only if it is halted without the mark, or has no history, and the
restart is not the agent's own; `meiva.self.restart()` ends its exec halted with the
turn unfinished, so it never counts as idle. After the claim `halted` is that
verdict: set, the agent was idle and reads `restart_accepted_text(source, message)`
("Restart was accepted from ..." plus `: {message}` when the restart row carried
a non-empty `content`); clear,
the turn was unfinished and claim adds no marker. The claim clears the mark, and
every invocation's input does.

The host reads the verdict when it applies the restart
(the Native session reports `restart_requested` with `halted` clear).
`apply_hosted_lifecycle` then queues, in the transaction that executes the restart,
one pending `system_note` (`lifecycle_restart`, the restart's own source) from
`restart_resume_note(source, message)`: who asked (and the optional explanation from
the restart row's `content`), that running code was terminated with its result in
the matching tool message, that shell sessions may not have survived. Nothing else is
asserted, because the writer does not know it. Once the apply has committed, the host
wakes the agent through its own scheduler (`AgentHost.bind_wake`), so the next turn
starts when this one ends; a host that is exiting refuses the wake, and the pending scan
finds the note on the next host (it also covers a host that bound no scheduler). The
claim renders the note and the model runs from the checkpoint. The lease-control path (an active impersonation lease) runs no
graph and never queues the note; a hard kill or a cancelled drain leaves the
checkpoint's turn abandoned, since each turn's first invocation starts halted.

An accepted Native foreground stop stays bound to its original invocation across action boundaries.

## The agent's own restart waits for the turn to end, on any harness

`meiva.self.restart` on an external harness, or from any harness with a `harness` in the overlay,
is recorded as a pending `restart` command (`source='self'`) carrying a `restart_transition`
(`base/agents/incarnation/restart_transition.py`): the target harness and the overlay to merge.
The home runner writes it after the gateway's usual validation
(`ops/lifecycle/deferred_restart.py`); nothing about the agent changes while its turn runs. The
command is never an interrupt (the watcher excludes `source='self'`, however long it waited), and
steering of messages that arrive meanwhile stops at it, so they stay pending. When the harness turn
or native execution returns, the claim takes the command first and alone and `handle_restart` ends the
invocation on every harness; the agent's own source is never idle, so the apply queues the note.
`apply_hosted_lifecycle` then stores the overlay and the harness, releases the incarnation, closes
the command and queues the note, in one transaction. A switch also closes the agent's current
`agent_harness_epochs` row and opens the next one in that transaction, with the lengths of the
record files it leaves and arrives in (read on this machine, see
[harness epochs](../../../base/agents/epochs/docs/epochs.md)); nothing is written to the outgoing
history, the epoch rows are what shows the switch. The note is the one text `harness_switch_note`
builds (the harness left, the harness now running, who asked, that nothing said before the switch
is visible to the new harness, and the agent's message as the handoff) for a switch, and the
restart-accepted text for a restart that kept its harness (the session resumes).
A command still claimed when its host died is claimed again by the next incarnation and applied then;
a command still pending when the agent crashes is superseded by the resurrection.
See [the decision](../../../docs/decisions/agents/graph/2026-11-11-self-restart-at-turn-end.md).
