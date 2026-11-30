# Agent-host graceful exit

`lifecycle/graceful_exit.py` is what a SIGTERM does to an agent-host whose
dispatcher is serving. Before that point (boot) and for SIGINT, the ordinary
KeyboardInterrupt route of `base/daemon/shutdown.py` still applies.
`sigterm_requests_exit` hands SIGTERM to the exit as a loop callback for the
duration of `serve_until_exit`; on leaving, a SIGTERM that arrived leaves the
signal ignored, so a retry cannot abort the exit it started.

## Who is signalled

Root's graceful stop sends this SIGTERM to the agent-host's **leader pid alone**
(`term_leader_only` on the unit, declared by the roster;
`services/supervision/meiva_root/stopping.py::signal_owned`). The host's
external-harness children (the Claude Code CLI, the Codex app-server) share its
process group, so a group TERM would end them within milliseconds (exit 143, app-server
stdout closed) and the drain's interrupt, which needs a live CLI to end the
turn at, would never run. With a leader-only TERM those turns end as a native
turn's do: the restart is reached at a boundary, or interrupts the call after its grace,
and the CLI is closed by the host's own cleanup. Once the host has exited, root sends
TERM to whatever it left in the group and escalates to SIGKILL of the group past the unit's
window, as for any unit. Force (`--mode force`, an escaped window) still signals the group.
The setting lives in root's manifest, frozen when root starts, and the signalling code in
the root process: a change reaches a running root only through a stop and start of root
(`meiva restart --only agent-host` does not reload it).

## Steps

1. **Close admission.** `TurnScheduler.stop_admission` refuses every later wake,
   stops a finished turn from looping into another, and returns the agents whose
   turn task still runs. The dispatcher and its sibling loops are cancelled.
   A refused wake loses nothing: its inbound stays pending in Postgres.
   The same step records whether an operator asked for the exit: the exit reads
   `status_journal.operator_stop_in_progress` once, when the signal arrives — true
   while a `meiva stop` / `meiva restart` journal (`run/lifecycle-op.json`, which a
   fleet update's per-host stop also writes) is open, before the deadline that
   operation recorded (the stop's timeout; the restart's stop plus start budget), and
   its writer is alive. The journal must also record this machine's current boot
   time (within five seconds of timestamp jitter): a previous boot's monotonic
   deadline is not comparable after a reboot, even if its writer pid was reused. Journals without boot identity do not mark
   an exit as planned. The deadline keeps a journal left open by a killed writer
   from reading as planned once its budget is over. Root's
   health replacement of a host it observed down sends the same SIGTERM but writes
   no journal, and the plugin watcher's own restart writes none either, so those
   exits are not planned. A turn that aborts during a planned exit (an external harness's CLI
   killed with the host, as before root signalled the leader alone or when the host is
   signalled as a group) emits `llm_turn_aborted` with
   `cause=planned_restart`, which `meiva-ops-llm-turn-aborted` leaves out; an abort
   in any other exit, or outside one, carries no cause and alerts.
2. **One lifecycle command per running turn (and passive notes when explained).**
   `serve_until_exit` consumes `$MEIVA_HOME/run/host-exit-message.json` once
   (`base/deploy/lifecycle/host_exit_message.py`; staged by `meiva stop`/`restart`
   or by `watch_plugins_for_restart`'s `PLUGINS_RESTART_MESSAGE`, with any stale
   file cleared at daemon boot). For each running turn the exit writes a
   `kind='restart'`, `source='system:restart'` inbound carrying that optional
   `message` in `content` through `base.agents.inbox.insert`, the same row a
   gateway restart writes, under the agent row lock a gateway restart or
   terminate also takes. An agent that already has an unfinished restart or
   terminate (an operator's) keeps that one and gets no second: the next host
   would apply both. When `message` is absent (`--no-message`), an idle agent has
   no turn task and gets nothing. When `message` is non-empty, `write_exit_idle_notes`
   inserts one passive `system_note` (`payload={"note_tag": "lifecycle_restart", "passive": true}`,
   `source='system:restart'`) for each eligible local live agent outside the
   in-flight turn set inside the same drain deadline: passive rows are excluded
   from `pending_wakes.scan_rows`, heartbeat selection and backoff resets,
   inspect's `pending_inbound`, and terminated-owner dead-lettering, so idle
   agents are not woken by the rollout and read the explanation in `created_at`
   FIFO order on their next ordinary wake. A turn task that has not started
   running, or not yet been admitted, is owed a `restart` too; its restart is
   durable, so counting it loses nothing.
3. **Drain.** The writes and the wait share one `HOST_GRACEFUL_EXIT_DRAIN_S`
   deadline, so a slow database cannot spend the stop ceiling before the turns
   are waited for. The restart takes effect where the turn is. A turn that
   reaches its next boundary first claims it there; a model call or code run in
   flight is interrupted once the restart has waited
   `RESTART_INTERRUPT_GRACE_S` (10 s), so a code run that ends sooner is not
   cut short ([Turn interrupts (cancel, terminate and restart)](../../../../../agent/graph/docs/turn-interrupts.md)). Then the graph
   ends, the checkpoint flushes, and the host applies the command: the row goes
   idling and ownership is released. If the turn was unfinished, the same
   transaction queues one pending `system_note` that continues it
   ([Agent Runtime Ownership](../../../../../agent/ownership/README.md)); a turn that had finished
   is idle and only reads "Restart was accepted from system:restart".
   A turn that ends before its next claim leaves the restart pending instead;
   the next host claims it. A turn that died with the process (an external
   harness's CLI killed with the host, as by a group signal or a crash, so its turn fails before it reaches the
   restart) is stamped as a crash; the next host's claim reads that stamp on the
   host's own restart (`source='system:restart'`) and treats the turn as unfinished,
   so the apply queues the continuation note and the agent wakes. Without the stamp
   the successor would read an idle agent, queue nothing, and the corpse reaper
   would terminate the agent after `CORPSE_REAP_GRACE_S`.
   `host_exit_drained` means every waited-for turn has ended, by either path.
4. **Shutdown.** `run` then performs its ordinary cleanup: the scheduler cancels
   whatever is left and `close_host_resources` joins remaining turn resources
   within the scheduler's existing unwind allowance. The agent host then drains
   [usage receipt staging](../../../../../base/lm/usage/README.md#replayable-usage-receipts)
   before closing its pools and removing its pidfile. Cleanup attempts every
   step and keeps any original boot or turn drain failure as the primary error.

A host that is not exiting wakes the resumed agent itself as soon as the apply
commits, through its scheduler. An exiting host has closed admission and refuses
that wake, so the next host's pending scan
(`scheduling/pending_wakes.py::scan_rows`) wakes every row with a pending inbound,
which is where the continuation note waits; the agent continues from its
checkpoint with that note as the input that starts the next model step. The scan
also discovers Meiva takeover rows with unapplied handoffs or plugin deltas,
including sessions retired by an upgrade without a pending inbound. Nothing
new is written at boot.

## A harness session that dies during the exit

Root's leader-only TERM is not the only way an exit can reach a harness child: if the
host's cgroup scope is torn down (systemd stops a scope after an OOM kill unless it
carries `OOMPolicy=continue`) or something signals the group, the CLI dies (exit 143)
while the host is draining. A turn whose session died is handed to the restart, as one
the restart interrupted, only when **both** hold: the host has begun its exit
(`TurnScheduler.in_stop`, true from the moment admission closes, read as
`MeivaContext.host_exiting`) **and** the agent has a pending or claimed `restart` row
(`harness_inbox.restart_owed`). The session death is `HarnessClosedError`, a failed
setup, or a fault naming no completed turn; quota exhaustion and stalls keep their halts.
The turn then ends halted and marked `interrupted_by_restart`, so the claim that takes
the restart queues the continuation note on the next host: no `FatalLLMStreamError`, no
error on the timeline, no corpse stamp. Inputs the harness never confirmed are retired
and named in a `turn_fault_lost_inbound` record, as in a crash.

The second condition is what keeps a turn from being lost silently. The exit writes the
restarts one agent at a time, and a write can fail (`host_exit_restart_failed`); a CLI
that dies before its agent's row exists would end at the claim with nothing to take, and
the next host would read an idle agent. In that window, and for a session that dies
before the exit began (the SIGTERM broadcast reaching the CLI ahead of the host's own
handler), the turn takes the original path: `FatalLLMStreamError`, an error on the
timeline, the corpse stamp that the next host's restart reads, and the continuation. A
turn that finished in error, or a session that dies with no exit in progress, is a crash
as before.

## Bounds

A turn still running at the deadline is logged as `host_exit_drain_timeout`
(ERROR: agent, last turn activity, restart inbound) and falls to the cancel
path. Its restart stays pending for the next host, which takes it as an idle
agent's: the step that was cut short is lost and the turn is not resumed, as in
a crash. (A turn the exit crashed is the exception above: the crash stamp makes the
next host resume it.) An agent left without a restart, by a failed write or one the deadline
cut off, is named in `host_exit_restart_failed`; its turn is still waited for.

The drain must outlast what its own restart sets in motion: the grace, the
interrupt watcher's next poll (`INTERRUPT_POLL_S`) and one
`CANCEL_UNWIND_TIMEOUT_S` to abort and flush. The clock lattice
(`base/deploy/timing.py`) requires that sum to stay below
`HOST_GRACEFUL_EXIT_DRAIN_S`.

`HOST_STOP_CEILING_S` covers the drain plus the scheduler's cancel unwind and
clock read, the resource join and room for the closes without a bound of their
own; the roster declares it as the unit's `stop_ceiling_s`, so root's TERM window
(ceiling plus `STOP_MARGIN_S`) derives from it. The lattice requires both sums to
stay strictly inside their bounds, the window inside the health round
([Root deployment wiring](../../../../supervision/meiva_root_glue/docs/meiva_root_glue.md)).
Root SIGKILLs a host that outlives it. A crash or SIGKILL writes no restart and
resumes nothing.

## Ordering

The generated manifest places the agent-host alone in stop tier `0`
(`STOPS_FIRST` in `meiva_root_glue/manifests.py`). Root's whole-tree stop
(`all_stop_waves`, used when launchd or systemd stops root) and
`meiva stop`/`meiva restart` (`root_driver.down_units`) both drain tier `0` to
completion before signaling later stop waves concurrently, so the agent-host
stops first: its draining turns still call ops, browser-mcp and the gateway, and
the data plane stops last. Root answers `down` only once the unit has exited.
Nothing drains the turns ahead of it: this exit is the only settling of running
turns a stop does.

Why: [the decision](../../../../../docs/decisions/runtime/processes/2026-10-20-host-graceful-exit-writes-own-restart.md)
and [the restart that interrupts and resumes](../../../../../docs/decisions/runtime/processes/2026-10-20-restart-interrupts-after-a-grace-and-resumes-by-a-note.md).


## Historical external terminate

The largest completed external `terminate` inbound ID fences older pending
work. The pending wake scan, admission recheck and both runner delivery paths
use that boundary. A historical self-terminate keeps unseen pending input
eligible. The optional normalization migration settles blocked rows with
`consumed_without_execution` while preserving their content and claim timestamp.
