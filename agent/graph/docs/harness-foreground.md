# Foreground input and interruption

One path hands inbox rows to an external harness, idle or mid-turn. The head of the inbox (chat, system
notes and heartbeats, contiguous, stopping before the first row of any other kind) is reserved as `claimed`,
rendered, and handed to the engine with `deliver()` after the invocation has subscribed to the session's
events. Whether the harness starts a turn for it or the running turn absorbs it is the harness's decision; the
foreground driver learns what happened from provider events. Control kinds (restart, interrupt, fork,
compaction) are barriers: nothing behind one is delivered until the claim has dispatched it, and nothing is
delivered at all while a restart is pending. The hosted path checks again under the
agent owner lock when it records submission, so a restart queued during prompt preparation
returns the reserved batch to the inbox. A restart replaces only the earlier unsent
continuation note and leaves the rest of the batch for the next run.
A batch made only of passive notes is not handed
over: it waits and goes along with the next input that is not passive. That holds after the empty rows settle too: a
batch whose only row that is not passive has no text hands over just its synthetic inputs, and its passive rows
are returned to the queue to wait.

A first wake with a live leased bridge may use an ordinary inbox peek
when the queue contains a deliverable head and every outstanding row is
ordinary pending input. Any claimed work, lifecycle/control row or known
session mismatch goes through the regular dispatcher and recovery checks.
The ordinary peek is a scheduling hint. Before preparation can change
state and before the foreground subscribes, the current writer locks
the owner and checks the queue again. If new
control work or an unresolved claim appeared, the driver returns to the
regular dispatcher without settling the control or marking any input
picked up. The provider record reconciliation, ordered reservation and
restart check at dispatch authorization still run.

A leased hosted runtime opens the writable reservation transaction and
takes the owner and active-route locks in one PostgreSQL exchange. The
owner and route are still read by consecutive statements, so a route
change committed while the owner lock was waiting is visible to the
fence. After matching the lease, the same transaction reserves the
ordered head, clears wake suppression if rows were reserved, and
commits in a second exchange. The pooled connection is restored on
borrow before either exchange. A lock timeout during reservation leaves the
head pending. The foreground retries the reservation after backing off and
continues reading events from the active harness turn. A connection loss
after reserve commit leaves the unsent reservation for the existing
reconciliation path.

The hosted fatal stamp writes the existing timeline execution fault
for any external turn that ends as crashed. The fatal metadata and
timeline both expose fixed copy. Exception details remain in internal
diagnostics. The browser renders the fault as an Error card, including
after refresh. The fault is attached to the provider turn when its
opening was recorded during the admission.


One wake's batch is one input, one harness turn, made of blocks: a text block for each synthetic input first (a
restart or resume note, a context reset, a continuation), then a text block for each row in queue order with the row's
images right behind it, then a text block for each pre-turn hook note, under the key of the first row that is not passive; the other rows are `Handed.carried` and settle, are returned or are lost together with the one acknowledgement; the synthetic inputs ride in it, and a refused or lost input is handed over again with them (a delivery the session could not
take returns them in `ExternalTurnResult.pending_inputs`, so the next external turn carries them too). Handing them over
one by one made the first input open the turn alone (a passive note, a hook note) and the person's message run as
a turn of its own about a second later. A wake with no row text (a restart note and a hook note, say) is one
input the same way: its synthetic inputs are merged in the same order under the first one's key, and a refused or lost one
is handed back whole. The images of the merged input are bounded together (15 MB), not per row; one that does not fit is
left out and a text block after the last row says so. When the CLI's record is read back for the timeline, the sent input expands back into the original inbound rows it carried. A batch of several rows marks them with `harness_input_key` in their
payload before it is handed over, so a later run rebuilds the group and asks the harness's record about that one
key (a requeue clears the mark). An interrupt request still pending when
an invocation starts was aimed at a turn that has ended; the invocation settles it before it subscribes, so it
cannot cut short the turn that answers the interrupt's message.

When the provider reports the input in its context (ACK 2, `InputInContext`),
`commit_handed` settles the exact
claimed cohort. Each member uses the same `ClaimAttempt` shape as Native
checkpoint settlement, with the row id and original claim time. Hosted
External acceptance additionally matches the submitted key and epoch. The
current writer's lease guards the transaction. The foreground searches its
active epoch for submitted attempts. A previous epoch's record stays with its
own binding. A stale attempt cannot settle part of a cohort. Replaying an acceptance for a settled hosted attempt returns
its existing association without another write. `external_accepted_inputs`
records the accepted key and epoch in the existing inbox payload. A legacy
continuation without a claim time can settle only a row that predates this
payload field.

A hosted chat leaves the pending strip when the writer selects its claim
for dispatch. Reserving a head batch is reversible and leaves its chats
pending. The dispatch transaction indexes each selected chat by original inbox
id, toggles its pickup marker and publishes a timeline head after commit.
The body, quote and attachments still come from the inbox. The storage
receipt uses the existing inbound-reference slot. Gateway returns it as
an ordinary input, and the receipt carries no provider delivery authority. A refusal can
return this claim to the internal queue, while the chat retains its original
timeline row and preparation receipt. Startup can repair an older authorized
claim whose legacy timeline-pending marker remains. A repaired input has no
pickup timestamp because that claim did not record the dispatch time.

Picking up a chat can divide the work shown in the conversation while the
provider continues the same turn. The live timing cursor advances when the
current provider turn confirms the input is in context. Work blocks and tool
results already open keep their original start times. The recorder can retain
a verified input's time within the provider turn without creating a second
visible message. Later scans use that time when reconstructing the next
work span.

Provider delivery is separate. A Claude Code user record can supply exact keys
for both its main UUID and merged sends. Antigravity can accept an original
numbered response or verifiable native evidence. `InputReceived` records
transport delivery and a turn ending settles nothing. A hosted loss
(`InputLost`) calls for reconciliation. A refused input (`InputRejected`)
returns to the queue with no claim time. The next hosted wire key includes
the prior submission watermark, so a late receipt names its original send. That
requeue is also a run boundary: the current invocation waits for its foreground turn to end and for a short
backoff, then exits without reserving the row again. `ExternalTurnResult.pending_inputs` retains synthetic inputs that rode with
the row. The next `run_external_turn` invocation makes the next delivery attempt, so a harness that refuses input
at a turn boundary is asked once per run rather than in an in-process loop. Settlement is per input (a wake's rows are one input): a delivery of several
inputs may be partly in context and partly returned.

The hosted foreground driver stays for as long as there is something to settle: it ends only when no
input is handed over and unsettled and no turn is running. Claude Code runs an input that missed the last
tool boundary as a turn of its own about a second after the original turn, so the invocation is still there
when that input's ACK 2 arrives; there is no window in which an acknowledgement has nobody to write it. New
inbound reaches a running invocation through the host's wake (`TurnScheduler` hands the wake of an agent whose
task is running to its engine), with `DELIVERY_FALLBACK_SECONDS` as a bound on a lost wake; the queue is not
polled while a turn runs.

A turn the CLI began itself while the agent was idle (a timer, a finished background task) enters the same
run: the host's wake finds an empty inbox, but the claim sees the engine's unpresented turn and the run's
subscription is primed with it. The run projects the turn like any other, with no line naming its cause; the invocation ends only when no input is unsettled, no turn runs and no event is waiting to be read.
The turn is presented once, by whichever run reads its start ([background work](../../../base/lm/harness/docs/background-work.md)).

Images of a message go to the harness as images (`HarnessInput.images`, built from the message's inlined
`image_url` blocks by `native_images`), with the "Attached images" path listing retained for rows whose images could not all be inlined. Bounds and the
per-CLI delivery are in [harness delivery](../../../base/lm/harness/docs/delivery.md).

Inputs without an inbox row (a restart note, a fork marker, a continuation after a context
reset, pre-turn hook notes, a visibility or delivery correction) are synthetic inputs in `ForegroundInput.harness_inputs`.
Each has a stable key and goes through the same `deliver()`. A fork's
first input is appended to the inherited conversation and never repeats the handoff.

A batch the session could not take at all (it failed to start, so nothing was handed over) goes back to the queue
untouched. A control row only blocks the rows queued behind it, by the same (created_at, id) order the claim uses,
so a message followed by a stop is delivered first and the stop is taken when it is out of the way. Passive deliverable rows do not block control claims: they wait for the next non-passive input. A control behind only passive notes is taken first. When a non-passive deliverable precedes control, its head batch carries the passive notes before control is claimed. Any other
failure of the invocation first gives every input handed over an explicit outcome (reconciled, or consumed as unconfirmed, as below)
and then raises.

An interrupt targets the foreground. The driver continues reading activity until the
executor reports the terminal outcome. A normal finish that races an interrupt
remains a normal finish. The interrupt request does not retire a healthy session
or stop independent background work. A provider that lacks scoped cancellation
reports it as unavailable and the foreground continues. Restart can also interrupt a hosted foreground.

## Inputs handed over and never acknowledged

A failure, an interrupt, a host abort or a restart can leave rows `claimed` that the harness never reported as in
its context. The caller reads the harness's durable record: Claude's transcript, Codex's
rollout or Antigravity's message queue. For hosted calls, ambiguous or absent
evidence preserves the original unresolved attempt. Re-delivering a row the record already holds would not be a harmless duplicate: Claude Code drops a
user message whose uuid its session already holds, after echoing it (see [halted turns](#halted-turns) below). `bridge.reconcile(keys)` reads the record once and answers, per
input, `IN_CONTEXT`, `PERSISTED_UNDELIVERED`, `NOT_FOUND` or `UNKNOWN`. The standalone Graph compatibility
path interprets those answers as follows:

| Record says | The row |
|---|---|
| `IN_CONTEXT` | `done`, like an ACK 2 (`commit_handed`) |
| `NOT_FOUND` | back to `pending` at its original position, delivered again in order |
| `PERSISTED_UNDELIVERED` (Antigravity's queue holds it) | stays `claimed`; the session adopts it and the harness's later facts settle it |
| `UNKNOWN` (Antigravity: no matching receipt) | consumed as unconfirmed, never sent again |
| no record exists (no session record, file gone) | consumed as unconfirmed (event `harness_reconcile_failed`) |
| a record exists but could not be read (I/O, an interface change) | stays `claimed` and the error propagates; the next wake reconciles again |

The hosted External runtime settles inputs from provider-native keys or a receipt
bound to the original transport request and session. An acknowledgement can
only invalidate timers observed before that request, so a terminal receipt
preserves timers created while its prompt was running. Claude Code echoes its
client message UUID and Codex reports the client ID on the parent user item.
Antigravity's native queue payload and read index establish receipt and delivery.
A successful ACP response establishes context only for its own request. The
transcript's legacy explicit key marker can confirm old input delivery when the
source is intact. Text/media matches, offsets and the old sidecar's heuristic
bindings may help render history. Those matches carry no delivery or output
authority.

A claimed hosted input with an indeterminate result retains its original key
and reconciliation status. The result of a complete record scan that omits a
key, or a sealed segment that contains no output, is insufficient to create a
replacement. An explicit transport refusal or proven unwritten input may be
sent again. A halted turn preserves every confirmed input and records the
breaker alongside any proven handbacks. The compatibility Graph path retains
its existing verdict treatment until retired.

On an Antigravity queue receipt, the hosted writer freezes the original cohort
and stores one independent stdin continuation under its own key and attempt.
Its journal sits on one original inbound row, with the continuation reference
on the rest of the cohort. The old and expanded schemas share this payload
contract. The scanner and foreground loader use the same ready predicate. The
host takes custody using the active owner fence, changes `planned` to
`dispatching`, then writes the synthetic prompt. Explicit unwritten evidence
can return that same attempt to `planned`. Lost receipts leave the attempt in
`dispatching` or `unknown` until the next evidence check. The original payloads
stay in the provider queue throughout.

A terminal or closed stream can trigger the final check. The normal foreground
stall budget also bounds the recovery deadline so a new owner can discover and
recheck an ambiguous dispatch with an empty inbox. The final check writes the
original verdicts and one `checked` seal in the same transaction. Claimed
inputs still waiting or unproven keep their original key without another
automatic continuation. When the record later changes, record recovery stages
a check of the original attempt in the transaction advancing the source cursor.
That check stays visible to the cold inbox scanner until the owner can settle
the attempt or defer it again.
A submitted claim tagged with a retired harness epoch stays in the inbox as
delivery history. The successor's wake scan, admission, and foreground recovery
only use claims they can reconcile in the active epoch. A refundable reservation
and an older claim without a recorded epoch remain eligible for recovery.

Order after a restart: the recovery input (`control-…`, `context-reset-…`, hook notes, `reconciled-resume-…`) is
the front of the first batch, then the rows in their original queue order, returned ones included; a pending
restart note (`lifecycle_restart`, written by the restart apply after the
older rows) is moved ahead of the rows in its batch (`recovery_notes_first`), so the agent learns it was restarted
before it sees the messages that are delivered again. The handoff or compaction reminder still rides the batch's
first input. An input the harness stored itself and delivers on resume is in the context before that batch, as
the harness decides. Inputs not in the context when a turn was interrupted are delivered as usual and become a
new turn.

Process generation: each frame carries the generation of the process that produced it, and the session record
keeps it (a required field; converge gives older records generation 0), so it grows across respawns, sessions
and host restarts. `Foreground` reads the bridge's generation when it starts and drops, before anything reads
it, a frame of an earlier generation (event `harness_event_stale`): turn names restart with each session and a
re-delivered input keeps its key, so a late frame of the old process must not end the new process's turn or
settle the re-delivered input. Synthetic inputs lost with a failed run (no row to return them to) are not
re-delivered.

The old CLI process. A killed host closes the CLI's stdin, and all three CLIs exit on that (observed on macOS by
SIGKILLing the host process while a Claude Code, Codex and Antigravity session was up: each CLI was gone within
four seconds, `agy`'s `start_new_session` notwithstanding). The session record keeps no pid and the host does
not wait for the old process before it resumes, so a CLI that survives its host (stuck in a tool, for instance)
is not detected; the facts above are the whole protection, and no process registry was added for it.

## Halted turns

A harness turn that runs out of quota or stalls halts the agent. The foreground
watchdog measures `harness_turn_stall_seconds` (default 900 seconds) from the last
harness event or input handover. Events being written or waiting to be read count
as progress. The external foreground driver owns this deadline independently of the native graph's node stall probe.

The live adapter can suspend the stall clock when every open turn has delivered
an `AssistantText` reply and the foreground planner is idle
(`ForegroundIdleReporting.foreground_idle()`). Antigravity samples the parent
trajectory. An unavailable sample, a running planner or an unanswered input
keeps the watchdog armed. The driver bounds the probe by the remaining stall
budget and checks elapsed silence after an inbound wake preempts the probe.
A declared timer may extend the silence floor until the current input wave has
a reply. Steer starts a fresh wave and releases the previous timer floor.

For clean EOF settlement of an open turn, the driver requires a matching settled
reply, normal ACP EOF, exit code 0, and the adapter's still-valid confirmation
of parked work at stream closure. Antigravity binds that confirmation to the
process generation, prompt request, activity epoch and expiry. Foreground
activity, schedule changes and cancellation invalidate it before the stream can
close. Confirmed schedules may supply evidence up to their due time. Protocol
errors and abnormal or unknown exits take the abort path with their diagnostics.
Claude Code and Codex close turns with `TurnCompleted` and keep the watchdog
armed while a turn is open. Idle TTL and LRU eviction read the session's
independent [background work inventory](../../../base/lm/harness/docs/background-work.md).

The hosted halt reducer records the breaker and returns only inputs with transport
proof of refusal or non-delivery. Verified context or output retains the original
attempt. Indeterminate input stays claimed for reconciliation. The compatibility
Graph path retains its former bounded transcript lookup and handback semantics.
A handback preserves the previous key and gives the next attempt a new one.
The turn's Error event and the harness anomaly (`harness_quota_exhausted` /
`harness_turn_stalled`) carry the failure details. Grafana alerts on these events
and on the delivery watchdog's fleet sample while a halt persists. Operator
recovery and new user input enter through the recovery breaker. An adapter can
give the stall watchdog a per-turn monotonic silence floor through
`TurnEngine.silence_floor_monotonic()`. Antigravity exposes this floor when a
verified provider schedule permits a quiet interval.

A handed-back row is handed over again under a new key, `inbound-<id>-handback-<n>`
(`base/agents/messages/harness_input_key.py`). Its first key is in the harness's record already, and Claude Code
drops a user message whose uuid (derived from the key) it already holds: it echoes the message, so the turn
opens and the row is settled as in the context, and then runs no turn and sends no result. On 2026-11-19 that
held 11 agents in a turn that never ended for 47 minutes, with every message behind the dropped one stuck
(task #7423); a row that was never handed back keeps `inbound-<id>`. The keys a row was handed over under before each handback stay
on it (`harness_handed_keys`), so the timeline still finds the row under the earlier handover the record holds.

Parent: [Harness turn](harness-turn.md).

## Blocked requests

A Claude turn that fails with HTTP 403 carrying the edge's own sentence ("Request not allowed", "blocked before reaching") never reached the API: a direct connection refused by region while the egress proxy is down. `base/lm/harness/faults.py::fault_is_request_blocked` recognises it, `session_recycle_reason` does not read it as an authentication failure, and a 403 with the API's own reason stays a fatal abort. With nothing delivered, `_finish_harness_abort` settles the inputs like a halted turn but records no breaker and keeps the session, then raises `HarnessTurnRetryError` carrying a synthetic continue input (`RETRY_AFTER_BLOCKED_REQUEST`, keyed by the blocked turn). `drive_external` sleeps the next of `REQUEST_BLOCKED_RETRY_WAITS_SECONDS` and runs the turn again with that input; when the waits run out the turn fails as a fatal stream error.

The waits double from 15 s to 240 s (465 s in all). The proxy comes back within about two minutes of a boot, so the schedule covers that with margin; a block that outlasts it is an outage a retry cannot clear.

## Hosted provider handoff

The inbox records a before-send reservation and then the actual provider input key under
the lease. The PostgreSQL transaction ID allocated after the owner lock is the accepted
watermark, so concurrent inbound row IDs and wall time do not set the order. The
transport receives this cut before writing. Reconciliation can release a reservation
whose send never started, keep a provider-owned queue entry, or preserve an unknown
attempt. A separate, deterministic stdin continuation for a persisted cohort is
fenced in its original inbox rows before dispatch.

An Antigravity planner probe protects the same front-end slot only inside its original
observation window for the current generation, turn and accepted cut. A reply cut
clears on steer. The provider timer silence floor, clean EOF evidence and resident
background custody are independently sampled. The slot remains held while the
foreground proof applies.

A foreground stop joins the original provider cancellation report even when a terminal
event arrives first. Observed remaining processes trigger retirement, and authentication
rejection records the durable recovery breaker independently of provider retirement.
A handback after a halt requires independent proof that the provider could not
have executed the original input. The inspector uses bounded input-keyed provider
records. An unverifiable or oversized segment remains indeterminate.

## Timeline visibility

All external harnesses read their timelines directly from the CLI's record
([harness turn](harness-turn.md#record-read-timeline-external-harnesses)). Settling an inbox row only updates
`inbound_messages` (`commit_handed`); no database timeline rows are written. Synthetic
inputs that no inbox row names (a context reset, a recovery note, a visibility correction) are sent to the CLI
without appearing as standalone user rows on the timeline.

A hosted foreground reply covers the input cohort named by its opening turn
and observed in context. An unanchored reply arriving after another input
joins that turn preserves the last proven answered watermark. A provider can
bind such a reply to explicit in-context input keys and the original process
generation. An older generation's watermark and EOF observations are ignored.

The interrupt watcher claims the original command and records its target
before requesting a provider stop. The command completes on a matching terminal
with an observed, settled foreground tree, or on proven isolation. A pending
isolation check survives owner handoff. Cancel reports retain process identities
and sweep results with command lines removed. Nonzero exits and unknown stream
end causes are recorded as failures even after an interrupted terminal.
