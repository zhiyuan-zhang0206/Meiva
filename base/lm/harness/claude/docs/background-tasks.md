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
    made up, which matches none of our inputs, so it stays part of the turn.
  - While none is, the CLI is expected to read it and answer in a turn of its own (below), so the
    session keeps the report and waits for that turn instead of delivering it.
- **The CLI's own turn.** For a finished command, a failed command (non-zero exit) and a Monitor that
  ended by itself, all idle, the CLI answered the notification: `task_updated`, `task_notification`,
  `background_tasks_changed`, a fresh `init`, the answer's content, and a `ResultMessage` with
  `origin = {kind: task-notification, producer: session-task, runId}`, with no echoed user message.
  An async sub-agent's report is answered the same way. That turn is observed like any other ([delivery](../../docs/delivery.md)):
  `TurnStarted(origin=HARNESS, cause=BACKGROUND_TASK)`, its text and tools attributed to it, one
  `TurnCompleted`. It is not read as our turn's boundary and not recorded as unsolicited output.
- **The wait.** The gap between the notification and the first frame of that turn is a model call
  (longer when the CLI adds its own nudge). The task is already reported
  and no observed turn exists, so for that gap the session counts one `turn` item per notification
  ("the CLI did not answer yet: ...") in `background_work()`, and the idle TTL cannot recycle a session
  whose command ran longer than the TTL before the CLI answers. A turn ends the wait of the oldest item
  when the CLI opens it with no origin or with the `task-notification` origin; a turn of ours or a timer's
  does not. After `ANSWER_WAIT_SECONDS` (120 s, several times the recorded wait) with no such turn, the
  wait item is dropped. The report stays in the event stream only: it is never handed to a sink or
  written to the agent as an input, because the CLI reads its own notifications.
- **A task stopped while idle is neither waited for nor delivered.** Stopped through the CLI's
  `stop_task` control request with the session idle, the CLI sent `task_updated(killed)` and `task_notification(stopped)`
  and then nothing more; the next input's turn knew the task had been stopped, so the CLI carries the
  notification into the next turn's context without a turn of its own. The session only records the report: delivering it would repeat what the CLI says
  itself and wake the agent for a task stopped on purpose.
- **Persistence.** The wait item is written to the session record, without an end time, with the other
  pending work, and stays there until the CLI answers or the wait lapses. A process lost before that
  leaves it: the next session tells the agent once what was pending (the summary line of the report)
  and clears the record. Once answered or lapsed the item is removed.
- **Known limits.** A turn the CLI opens by itself usually carries no origin when it opens (the
  origin is only on its `Result`), so the pairing cannot tell the turn that answers a notification
  from another CLI-started parent turn, such as a Monitor's per-line event turn. Such a parent turn
  also ends the oldest wait in first-in-first-out order, and the real answer, when it comes, ends
  nothing twice. A notification the CLI never answers within the wait reaches the agent only through
  whatever the CLI carries into its next turn.
- **Not verified.** The origin a real timer turn carries on its `Result`; the status and the turns that follow a Monitor's timeout notice; whether the CLI merges
  an input of ours that races a notification's turn into one turn or runs two.
- Nothing is held for the CLI's own turn: an input delivered meanwhile is written to the CLI, which
  runs it behind its own turn, and the events say which turn it entered.

## Stopping them

`system/task_started` and terminal `system/task_updated` frames keep the set of tasks the
CLI says are running. `close()` sends a `stop_task` control request for each one before
closing the transport, which is also why the close path's residue check no longer reports
a background command's children as leftovers. The stops race the session reader: if stdout
closes or the reader fails first, pending control requests fail immediately and close proceeds
straight to stopping the process tree. `interrupt()` stays what it was — it ends the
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
(observed on CLI 2.1.322). Each output line wakes
the CLI as a turn of its own (`origin.kind` `task-notification`) with no Task frame, so those lines
neither start nor end anything here. The timers the model sets with `CronCreate`,
`CronDelete`, `CronList` and `ScheduleWakeup` are followed from those tool calls and their
results (`ScheduledWork` in `inbound.py`). They live only in the CLI
process and do not survive a resume. No event says one fired, so a one-shot timer stops
counting a few minutes after its due time and a recurring cron at `CronDelete` or the CLI's
30-day expiry (`CRON_EXPIRY_SECONDS`, extended from 7 days in Claude Code `v2.1.330+`; verified
on `2.1.358`); `CronList` replaces the cron set when it is in the stream. While any of
this is pending, the host keeps the session out of the idle TTL
([background work](../../docs/background-work.md)).

Probed on CLI 2.1.322 (2026-12-18, `--input-format stream-json`), a fired `ScheduleWakeup` opens a turn
of the CLI's own whose record row is an `isMeta` `user` row with `turnOrigin` `scheduled`,
`wakeupSource` `loop_wakeup` and the timer's prompt as its text, and no `origin` field; on stdout the
CLI reports it as a `command_lifecycle` of a uuid it made up, carrying `wakeup_source` and
`scheduled_for`. The transcript reader takes that row as a scheduled-wake origin
(`parse.py`, fixture `transcript/tests/fixtures/scheduled_wakeup`). Closing stdin is not the same
for every kind of pending work: the CLI waits for a background Bash, an async sub-agent and a
`Monitor` to end, answers their reports in turns of its own and then exits by itself, but it exits at
once while only a `ScheduleWakeup` or a session `CronCreate` is pending, and the timer is lost
(`CronCreate` says so in its result: "Session-only (not written to disk, dies when Claude exits)").
A host that reclaims an idle CLI by closing its stdin therefore counts a pending timer as work.

## Outliving a host turn

MMHR keeps Claude's session resident while it holds work. Claude can start a turn for a finished task
or a fired timer. The session reports that turn on the same event stream as deliveries and can
attribute a queued command to it. MMHR reads the Claude record from the opening prompt to the
completed assistant message and projects the resulting turn once. A public reply gets its own
sequence, unread status and notification eligibility. A quiet completion has no publication.
