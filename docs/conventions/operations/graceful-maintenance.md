# Stop, restart, and resume a cluster

The legacy cluster lifecycle CLI, with its stop, restart and start verbs and their
shell-session, browser, extras, infrastructure and service selection choices, was retired.
What runs in production is the agent host, and its planned restart is part of `meiva update`,
which rolls a release out through `meiva-root` (`--hosts` or `--all` for more than this host).
Merging a PR does not deploy it ([runbook](../runbook.md)).

## Restart into a release

- `meiva update --stage-only --repo PATH --ref <sha>` stages the release and runs its preflight while Hosts keep serving.
- `meiva update --activate-only --ref <sha>` (or `--ref rel-<10hex>`; `--repo` optional for a full SHA or `rel-<10hex>`, mutually exclusive with `--stage-only`) skips packing and staging and sends `/root/v1/activate` directly. It then asks the Host to stop admitting turns and waits for running turns (up to
  120 seconds; `--force` skips the wait), points `current` at the release, reloads Agent Host,
  Web and the installed release sidecars, and checks the host commit, sidecar processes and Web.
  Only a Host whose core does not serve fails the update: it leaves `current`, `previous` and
  the units as they are; the repository has no rollback command (see the
  [runbook](../runbook.md#updating-a-networked-cluster)). Web, a sidecar or a bridge that does
  not work is listed as degraded, and so is what the Host itself reports. Web works when it owns
  the loopback listener from the target release's `ui/web` directory and returns HTTP 200 on
  `/login`.
- `meiva fleet status` reports each host's releases and health.

When the host job has been unloaded, activation bootstraps it after switching
`current` from the host plist rendered by the typed deploy owner in the selected
release, then waits for health.

`--force`, also on `meiva stop`, skips the wait for turns, not the wait for processes. Whoever stops a
service waits until its process is gone, for at most 60 s: launchd kills it 30 s after it asked it to end
(`ExitTimeOut`), and the rest is for launchd to do so. The bound is in `LaunchdSupervisor`, so no caller
can set a shorter one.

## What an open Web tab shows

Keep a conversation open on the Host being updated. Its existing SSE stream
carries an `updating` control comment as quiesce begins. An unannounced
disconnect shows a reconnecting banner. Reads pause while the tab reconnects
with backoff. The banner clears when the same release returns.

The Host identifies its serving commit on every `/api/…` response with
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

**The agent host settles its own turns.** On SIGTERM it refuses new turns and interrupts each
running one. An external CLI gets its in-band interrupt first; closing the session then ends its
stdin, and the SDK terminates the process only if it has not exited after its grace. A Meiva Harness
turn ends while its session closes. A step that is waiting for a harness, such as a write or a start,
is cancelled first; the harness's record tells whether the input arrived. All Agents share one
deadline, counted from the signal: a harness that still runs after 18 s is killed. After 25 s the host
process leaves by itself with exit code 1, whatever it still waits for, and the next host settles the
rest. launchd would kill it at 30 s
([decision](../../decisions/runtime/processes/2026-12-23-a-stopping-host-has-one-deadline.md)).
Before the interrupt the host marks the turn in progress
(`host_open_turn` in `agent.db`) with the cause and the time.

A turn cut short after it had read its input leaves the Agent one System Note
(`invocation/settlement/stop_note.py`). The note gives the cause (restart, deploy, or an end without
a clean stop), the time, every input it cut off, the last recorded tool call and the background work the stop
ended. The input is not replayed. Whether the turn was cut short is the Host's own knowledge that it
still ran, not what the harness recorded: some write an error for it. The next host delivers the note,
first in one batch with the messages that arrived meanwhile. A turn that completed and a turn the user
stopped leave no note, even when the stop came while the Host was already closing the session.
The inputs of a turn the user stopped are recorded in `host_stopped_input` and are not offered again,
even when the turn left no record. Inputs whose outcome is uncertain are recorded there too
([decision](../../decisions/runtime/processes/2026-12-23-a-gap-holds-only-the-inputs-it-names.md)).
After three such notes with no completed turn between them the Agent stays idle, and its timeline
says so. See [the decision](../../decisions/runtime/processes/2026-12-23-every-stop-leaves-one-note.md).

A close can fail halfway, for example when the database refuses a write. While the Host runs, the
Agent gets no input and no other session until the close is done; its lane tries again with the delay
it uses for every failed step, or at the next message. After four failures in a row the timeline says
once why the session does not close; the lane goes on trying. A Host that is stopping tries once more and
then leaves the turn to the next Host, which settles it as after a crash (below). It never holds up
or ends the other Agents.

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

A crash, a `kill -9` or a power loss writes nothing on the way out. At startup the host finds the
turn that is still recorded as in progress, marks it as ended without a clean stop, reads the
harness's record, and leaves the same note under the same rules. An input the harness never read is
offered again instead. An input whose outcome the record does not tell is not: the note names it when
it belongs to the interrupted turn, and a failed timeline item names it otherwise. When the record
cannot be read at all, the inputs wait until it can, and the note says so. While the host runs, that
is bounded too: after four sessions in a row that failed before they read an input, the input becomes
a failed turn with the reason on the timeline.
