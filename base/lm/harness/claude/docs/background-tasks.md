# Background tasks in a Claude session

A `Bash` command the model starts with `run_in_background=true` outlives its turn:
the agent answers and goes idle, and the CLI reports the command's end later. Two
messages carry that report, and the adapter treats them differently because they
mean different things.

- `TaskNotificationMessage` is the report itself. It maps to
  `UnsolicitedOutput(source="task-notification", text=..., tool_use_id=...)`. The adapter
  retains the provider's call identifier and records the task ID, status, summary and output file
  path in the event stream. What else happens depends on whether a turn is running:
  - While one is, the running turn already received the notification in its own context, so
    nothing more happens (recorded: a `TaskStop` inside the model's own turn). The record files it as
    an `attachment/queued_command` row with the `task-notification` origin and a `source_uuid` the CLI
    made up; the turn's proof reads that row as part of the turn (`HumanInput.absorbed_report`), not as
    a second input that would leave the turn unproved.
  - While none is, the CLI is expected to read it and answer in a turn of its own (below), so the
    session keeps the report and waits for that turn instead of delivering it.
- **The CLI's own turn.** For a finished command, a failed command (non-zero exit) and a Monitor that
  ended by itself, all idle, the CLI answered the notification: `task_updated`, `task_notification`,
  `background_tasks_changed`, a fresh `init`, the answer's content, and a `ResultMessage` with
  `origin = {kind: task-notification, producer: session-task, runId}`, with no echoed user message
  (`tests/fixtures/background_bash.json`, `background_ends.json`; `subagent_background.json` shows it for
  an async sub-agent). That turn is observed like any other ([delivery](../../docs/delivery.md)):
  `TurnStarted(origin=HARNESS, cause=BACKGROUND_TASK)`, its text and tools attributed to it, one
  `TurnCompleted`. It is not read as our turn's boundary and not recorded as unsolicited output.
- **The wait.** The gap between the notification and the first frame of that turn is a model call
  (about 15 s on the recordings, longer when the CLI adds its own nudge). The task is already reported
  and no observed turn exists, so for that gap the session counts one `turn` item per notification
  ("the CLI did not answer yet: ...") in `background_work()`, and the idle TTL cannot recycle a session
  whose command ran longer than the TTL before the CLI answers. A turn ends the wait of the oldest item
  when the CLI opens it with no origin or with the `task-notification` origin; a turn of ours or a timer's
  does not. After `ANSWER_WAIT_SECONDS` (120 s, several times the recorded wait) with no such turn, the
  kept report goes to the sink with its call identifier in the text when available. The host writes it
  as a `system:harness` inbound and the wait item is cleared.
- **A task stopped while idle is neither waited for nor delivered.** Stopped through the SDK's
  `stop_task` with the session idle, the CLI sent `task_updated(killed)` and `task_notification(stopped)`
  and then nothing for 32 s; the next input's turn knew the task had been stopped, so the CLI carries the
  notification into the next turn's context without a turn of its own (`background_ends.json`,
  `stop_idle_*`). The session only records the report: delivering it would repeat what the CLI says
  itself and wake the agent for a task stopped on purpose.
- **Persistence.** The wait item is written to the session record, without an end time, with the other
  pending work, and stays there until the CLI answers or the fallback delivers the report. A process
  lost at any point before that, inside the wait or after it lapsed, leaves it: the next session tells
  the agent once what was pending (the summary line of the report) and clears the record, and it sets no
  timer, so the report is not also delivered to the sink. Once answered or delivered the item is removed.
- **Known limits.** A turn the CLI opens by itself usually carries no origin when it opens (the
  origin is only on its `Result`), so the pairing cannot tell the turn that answers a notification
  from another CLI-started parent turn, such as a Monitor's per-line event turn. Such a parent turn
  also ends the oldest wait in first-in-first-out order. The consequence is that this item no
  longer takes the fallback, and the real answer, when it comes, ends nothing twice. The agent can read
  a report twice when the answering turn only starts after the wait lapsed, or when the CLI runs an input
  of ours inside the wait and carries the notification into it.
- **Not verified.** The origin a real timer turn carries (`timer_wake` in `background_wake.json` is
  constructed); the status and the turns that follow a Monitor's timeout notice; whether the CLI merges
  an input of ours that races a notification's turn into one turn or runs two.
- Nothing is held for the CLI's own turn: an input delivered meanwhile is written to the CLI, which
  runs it behind its own turn, and the events say which turn it entered.

## Stopping them

`TaskStartedMessage` and a terminal `TaskUpdatedMessage` keep the set of tasks the
CLI says are running. `close()` asks the CLI to stop each one before it disconnects,
which is also why the close path's residue check no longer reports a background
command's children as leftovers. The CLI answers a stop on the stream the session's
reader drains, so the stops race the reader: a reader that has already ended (the
SDK's read failed, or the CLI closed its stdout) or ends first sends the close straight
on to `disconnect()` instead of waiting out the SDK's control-request timeout while the
CLI keeps running unreachable. `interrupt()` stays what it was — it ends the
running turn, not a background task — and a task stopped that way reports `killed`
through the update message, sometimes with no notification behind it. That case is
cleared from the set but not delivered as a report: the report the agent would have
read is the notification's.

## Counting them as pending work

The same task set backs `ClaudeSession.background_work()`, with each task's description
and kind (command or sub-agent). A `Monitor` call is one of those commands: the CLI announces it with
`TaskStarted(task_type=local_bash)`, ends it with `TaskUpdated(completed)` and a `TaskNotification`
(`TaskStop` gives `killed` and `stopped`), so a session whose only work is a Monitor stays out of
the idle TTL until its source ends or is stopped
(fixture `tests/fixtures/monitor_background.json`, recorded on CLI 2.1.322). Each output line wakes
the CLI as a turn of its own (`origin.kind` `task-notification`) with no Task frame, so those lines
neither start nor end anything here. The timers the model sets with `CronCreate`,
`CronDelete`, `CronList` and `ScheduleWakeup` are followed from those tool calls and their
results (`ScheduledWork` in `inbound.py`; fixture
`tests/fixtures/scheduled_work.json` holds the recorded shapes). They live only in the CLI
process and do not survive a resume. No event says one fired, so a one-shot timer stops
counting a few minutes after its due time and a recurring cron at `CronDelete` or the CLI's
seven-day expiry; `CronList` replaces the cron set when it is in the stream. While any of
this is pending, the host keeps the session out of the idle TTL
([background work](../../docs/background-work.md)).

## Outliving a host turn

An agent-host turn opens a Claude session, runs one turn and closes it, and `close()` stops every
task above. A turn that completes with `background_work()` still non-empty therefore keeps its session
open instead (`HostClaudeResident` in
`services/agent_runner/agent_host/invocation/provider/claude_resident.py`, owned by the agent's
`HostClaudeResidents` in `external/host_claude_resident.py`):

- **Reports.** The CLI's own turn over a finished task (above) is answered inside the process and
  nobody else saw it. Its text is written to the agent's inbox as a `system` chat input that says
  what the session already answered, so the agent's next foreground turn tells the user what matters.
  A report the CLI did not answer within `ANSWER_WAIT_SECONDS` reaches the same path through
  `route_unsolicited`. The operation key is the session id, the record offset and a digest of the
  text, so a retried write is a duplicate, not a second input.
- **Inputs meanwhile.** A foreground input for the same agent generation and session is delivered to
  the kept process, after any turn the CLI is running by itself, and proved from the record floor
  captured before the delivery, like any other host turn. When the kept process cannot take it, it is
  closed and the input starts a fresh process on the same session.
- **End.** The session closes when the CLI reports no background work and no turn is open, after
  `RESIDENT_MAX_SECONDS` (6 h), when the agent stops being writable here or changes generation, and when
  the host retires or closes the agent. While it is open its items are the agent's schedule work.
  Closing it while the CLI still reports background work (a host restart or deploy, the 6 h limit, a
  new session, or a CLI that died) stops that work, so the agent gets a `system` input listing what was
  stopped: nothing else would ever report back from it, and an idle agent would wait for it forever.
- **Limit.** Host SDK tools are registered per turn for the turn's running claim, so background work
  that outlives its turn cannot call `meiva.*`; it can still use the CLI's own tools and files.
