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
  wait item is dropped. The report stays in the event stream only: it is never handed to a sink or
  written to the agent as an input, because the CLI reads its own notifications.
- **A task stopped while idle is neither waited for nor delivered.** Stopped through the SDK's
  `stop_task` with the session idle, the CLI sent `task_updated(killed)` and `task_notification(stopped)`
  and then nothing for 32 s; the next input's turn knew the task had been stopped, so the CLI carries the
  notification into the next turn's context without a turn of its own (`background_ends.json`,
  `stop_idle_*`). The session only records the report: delivering it would repeat what the CLI says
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

Every host turn of a Claude agent runs in the agent's one resident CLI (`HostClaudeResident` in
`services/agent_runner/agent_host/invocation/provider/claude_resident.py`, owned by
`HostResidents` in `external/host_residents.py`). The turn settles and the process stays,
so the work above keeps running and its reports arrive in the same process:

- **Reports.** The CLI's own turn over a finished task or a fired timer (above) carries no input of
  ours. When the CLI reports a turn result, the resident folds the record ledger over the rows the
  CLI wrote since the process opened (`prove_cli_turns` in `provider/claude_record.py`) and proves
  every closed, input-less turn it started by itself and has not reported yet: the rows from the
  turn's opening row (its `promptId`) to the last row of the message that ends it. A turn read
  late, after the next input already ran, is still proved on its own.
  The host records each proof as one immutable `host_cli_turns` row
  (`settlement/cli_turns.py`), keyed by the session and the CLI's `promptId`, so a repeated report
  is a duplicate, not a second turn. It never passes the inbox or admission. A turn with a visible
  answer appends a publication (`cli_turn_result` in `external/host_record.py`): the answer lights
  unread, counts as the agent's last message and shows on the timeline at its write-time stored
  sequence, after every row already written including a pending inbox row. Its model calls, read
  from the same proof
  (`cli_turn_usage`), go into `host_llm_usage_ledger` in the same write, so a recorded turn never
  lacks its usage. A notification the CLI did not answer publishes nothing.
- **Inputs.** A foreground input for the same agent generation, session and CLI shape is written to
  the resident at once, also while the CLI runs a turn of its own: the CLI owns its queue
  ([decision 2026-12-18](../../../../../docs/decisions/2026-12-18-external-cli-owns-its-truth.md),
  rule 3). If the CLI runs the input as its next turn, the input is proved from the record floor
  captured before the delivery. If the CLI joins it to its own turn at a tool boundary (a
  `queued_command` attachment naming the input's uuid), that turn answers the input: the turn is
  not reported on its own, and the input is proved from the floor held before the turn
  (`prove_absorbed_turn`), where the record ledger must show the CLI's own turn consuming exactly
  this input and completing. A resident that cannot take the input is closed and the input starts a
  fresh process on the same session.
- **Interrupts.** Stopping a turn interrupts it in band (`HostClaudeResident.interrupt`): the CLI
  ends the foreground turn and keeps its background work, which reports afterwards as usual. A CLI
  that does not settle the interrupt within the policy's bound is closed instead.
- **End.** The policy and causes are in [background work](../../docs/background-work.md#when-a-cli-process-is-closed).
  A CLI that dies ends its resident at once, so its work stops counting as the agent's schedule
  work and the next input resumes the record in a fresh CLI. Closing a resident while the CLI still
  reports background work (a host restart or deploy, a configuration change, an operator stop, or a
  CLI that died) stops that work, so the agent gets a `system` input listing what
  was stopped: nothing else would ever report back from it, and an idle agent would wait for it
  forever. A stop gives one System Note (`stage_stop_note` in `invocation/settlement/recovery.py`):
  when it cancelled a running turn, that turn's settlement writes the note with the interrupted
  inbox and the stopped work (`HostResidents.stopped_work`); any other close writes it with the
  stopped work alone.
- **SDK.** The resident holds one `ProcessSDKRegistration` (`provider/sdk_tools.py`) for its CLI: the
  first input registers the CLI process for the agent and generation, later inputs keep that
  registration, and every close path closes it, a dead CLI included. Background work and the CLI's
  own turns therefore call `meiva.*` for as long as the CLI lives. A change of the CLI shape closes
  the resident and the next input opens a new one.
