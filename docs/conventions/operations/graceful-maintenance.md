# Stop, restart, and resume a cluster

The legacy cluster lifecycle CLI, with its stop, restart and start verbs and their
shell-session, browser, extras, infrastructure and service selection choices, was retired.
What runs in production is the agent host, and its planned restart belongs to the agent-host
deployer, `python -m scripts.host_ops.host_deploy` (flags in
`scripts/host_ops/host_deploy/cli.py`). Its `host` commands act on **one host's home**;
`fleet` rolls a release across the hosts named in the fleet deploy config. Merging a PR
does not deploy it ([runbook](../runbook.md)).

## Restart into a release

- `host stage --source <checkout>` stages a standalone Agent Host release and runs its
  preflight.
- `host activate --release <id>` waits until the home has no running turn (up to
  `--drain-timeout-s`, default 120 seconds; `--force` skips the wait), points `current` at the
  release and restarts the agent host's launchd job. If the health probe does not pass within
  `--health-timeout-s`, the command exits nonzero and the host stays on the new release.
  A prepared fleet release uses the same cutover: it reloads Agent Host, Web and the installed
  release sidecars and checks the host commit, sidecar processes and Web. Web must own
  the loopback listener from the target release's `ui/web` directory and return HTTP 200
  on `/login`. A failure leaves `current`, `previous` and the units as they are and reports the
  services restarted so far; the repository has no rollback command (see the
  [runbook](../runbook.md#updating-a-networked-cluster)).
- `status` reports the host layout.

When the host job has been unloaded, activation bootstraps it after switching
`current`. It uses the selected release's prepared host plist when present, otherwise the
installed LaunchAgent plist used by local staging, and still waits for health.

Standalone host restarts send the job SIGTERM and wait 30 seconds for exit before
falling back to `launchctl kickstart -k`. Fleet releases unload each job, wait for its
old process to exit, and load the installed plist again. Fleet release pruning runs
after a successful cutover, while prepare can reclaim staging space.

## What an open Web tab shows

Keep a conversation open on the gateway being updated. Its existing SSE stream
carries an `updating` control comment as quiesce begins. An unannounced
disconnect shows a reconnecting banner. Reads pause while the tab reconnects
with backoff. The banner clears when the same release returns.

The gateway identifies its serving commit on every `/api/…` response with
`X-Meiva-Release: rel-<full commit SHA>` (`unknown` when unavailable). The
Web document carries the same header for the commit of its own process, so
the tab waits for the matching Web process before refreshing. A different
release or a failed Next.js build asset shows the updated banner. An empty
composer refreshes automatically once per release per tab. With unsent text,
Refresh is available once the tab has saved the draft. Send or remove unsent
attachments before refreshing. If the API rolls back to a healthy release
without the header, the updated notice clears and a manual Refresh is
available once Web is healthy.

Both ends need this behavior to display the quiesce notice. Observe it on a
cutover from a release that already includes it.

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

Cold Meiva Harness admission consumes the saved checkpoints.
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
