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
2. **One lifecycle command per running turn.**
   `serve_until_exit` consumes `$MEIVA_HOME/run/host-exit-message.json` once
   (`base/deploy/lifecycle/host_exit_message.py`; staged by `meiva stop`/`restart`
   or by `watch_plugins_for_restart`'s `PLUGINS_RESTART_MESSAGE`, with any stale
   file cleared at daemon boot). For each running turn the exit writes a
   `kind='restart'`, `source='system:restart'` inbound carrying that optional
   `message` in `content` through `base.agents.inbox.insert`, the same row a
   gateway restart writes, under the same agent row lock. An agent that already
   has an unfinished restart keeps that command. Idle agents have no turn to
   resume. The snapshot also covers turn tasks that have yet to start or complete
   admission.
