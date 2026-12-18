# Stop, restart, and resume a cluster

The legacy cluster lifecycle CLI, with its stop, restart and start verbs and their
shell-session, browser, extras, infrastructure and service selection choices, was retired.
What runs in production is the agent host, and its planned restart belongs to the cutover,
`python -m scripts.host_ops.host_deploy.cutover_bootstrap`. It rolls a release across the hosts
named in the fleet deploy config (`--targets` for some of them). Merging a PR does not deploy it
([runbook](../runbook.md)).

## Restart into a release, or back out of one

- Without `--apply` the cutover only plans. With it, it stages the release on every target.
- Before activation it drains the running host through `/host-local/quiesce` and copies
  `state/host.db` to `state/backups/cutover-<release>/host.db`; a drain or a copy that fails
  refuses the cutover with nothing activated.
- It backs up the LaunchAgent plists, the entry scripts and every config file it changes under
  `state/backups/cutover-<release>/`, points `current` at the release and reloads the host's
  launchd job with `launchctl bootout` and `bootstrap`, so launchd runs the derived plist's
  arguments. If the health check does not pass within the target's `health_timeout_s`, it
  restores the previous release, plists and config and reloads them.
- A rollback is a cutover to the earlier commit.
- `python -m scripts.host_ops.host_deploy status` reports the host layout.

`launchctl bootout` stops the job with SIGTERM; the cutover waits up to 60 seconds for the old
process to exit before it bootstraps the job again
([host-local](../../../services/agent_runner/agent_host/lifecycle/docs/host-local.md)).

## What the agent host does on SIGTERM

**The agent host settles its own turns.** On SIGTERM it refuses new turns,
writes one `restart` per running turn, lets each turn reach it (a model call or code
run in flight is interrupted after the restart has waited its 10-second grace), and
exits; the same transaction that applies a restart queues the note that continues an
unfinished turn. A note turn that a later restart interrupts is unfinished too and gets the
next note, up to three notes in a row for one interrupted input
(`MAX_RESTART_NOTES_IN_A_ROW` in `invocation/settlement/recovery.py`). A turn still running when the host's
budget (30 seconds) is spent is named at ERROR, cancelled, and not resumed: the step
it was in is lost, as after a crash.

An external CLI's turn is cancelled at once: the cancel sends the CLI's in-band interrupt, the close
then ends its stdin, and the SDK terminates the process only if it has not exited after its grace.
That stop leaves one System Note (`stage_stop_note`) naming the interrupted inbox and any background
work the close stopped, with the same three-in-a-row bound. The next host takes every restart and
continuation note the exit left, through its pending scan.

Cold native admission consumes the saved checkpoints.
Idle agents remain idle; pending work can continue; terminated agents remain
terminated. A graceful exit preserves completed tool results. No lifecycle
command can guarantee exactly-once external effects if a process crashes after
the external effect but before its result becomes durable.

A running agent host exits gracefully only if the code it loaded has the graceful
exit; updating source on disk does not update an imported running process. **The
first deployment of a change to that exit is not protected by it**: the host being
replaced still exits the way its loaded code does. Establish and verify the one-time
cutover procedure against the actual running version before switching to it.

## Recovery at startup

Host startup settles its machine's `running` rows to `idling` and queues their
continuation notes in the same transaction
(`agent.ownership.boot_recovery.recover_interrupted_turns_at_start`; one host per machine).
For already-idling agents, startup only repairs open runtime turn boundaries.
The next admission takes each agent under the new boot and continues from durable state.
