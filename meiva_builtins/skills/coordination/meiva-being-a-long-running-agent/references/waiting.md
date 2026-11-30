# Waiting and monitoring

Read this reference only for the task or mode selected by the skill entrypoint.
Run command examples from the original skill directory unless they specify
another working directory.

## Wait with event delivery and bounded helpers

Arrange the next wake in the same turn you commit to a follow-up. Reuse an
existing schedule or event if it covers the same action and timing.

- **An event will arrive**: use its existing delivery, such as a user or peer reply
  or a background task's completion. Confirm which event will reach you.
- **A known time is due**: register one `meiva.schedules.at` with a message that
  names the next action and points to the task record.
- **Only a condition can be checked**: register a bounded `every` or `cron` script
  that reads the condition once. Send one message when the result needs action.
- **Judgment is due on a recurring cadence**: use a recurring message schedule
  with a defined end condition.

Record the next action and its trigger in the task file. For a schedule, keep the
returned ID, next fire, and stop condition. On resumption, read that record and
cancel a finished watch or timer if it would still fire.

Read `meiva.help(meiva.schedules)` for trigger and lifecycle contracts. Use
`meiva.shell.run_background(..., ttl=...)` for a bounded event-stream wait; inspect
or stop its returned session through `meiva.shell.sessions`. Use
`meiva.skills.meiva_guide.schedules` for timed and recurring work. Each scheduled
payload checks once and exits; the manager owns its next fire. Agent-owned
schedules cancel on owner termination by default; choose `keep` explicitly for
independent work. Peer messages already provide a wake path; reuse that delivery.

Record a baseline when arming a custom probe, along with its target and as-of
time. Wake only when the awaited condition needs action, including if it already
holds on the first check. Keep healthy samples in logs. Treat probe failures as
failures, not as an unmet condition; alert after repeated failures and stop when
the target is definitively gone. Use stable paths and refresh copied state before
checking it. Make a failed wake send visible (log it and exit non-zero) when a
lost wake would leave the task unattended.

The meiva-goal skill's `scripts/watch_idle.py` (`meiva.skills.meiva_goal.path`) is a reference body for an idle-agent wait.
Read it only when implementing that wait; it uses authoritative status checks
and exits 2 when its wake send fails. Do not start a duplicate monitor.

### pause_heartbeat

When you are deliberately waiting (a watcher is armed, a peer is working),
suppress the idle check-in nudge with `meiva.self.pause_heartbeat(duration)`. Use
a watcher to know when the wait is over. Do not use one in place of the other —
the heartbeat wake carries no signal about the event you are waiting for. And
do not use either in place of ending yourself: when the wait is over and the
task is done, terminate — do not re-pause the heartbeat.

#### Exponential backoff

Each `pause_heartbeat` call and each heartbeat wake costs a turn — the model
runs, a token budget is consumed. When the user or a peer is away for hours or
days, a fixed-duration pause (e.g. 1h) causes many wasted turns. Use exponential
backoff to stretch the pause window while keeping the agent reachable:

| Consecutive idle turns | Pause duration |
|------------------------|---------------|
| 1st | 1 hour |
| 2nd | 2 hours |
| 3rd | 4 hours |
| 4th+ | 8 hours (cap) |

**How to track**: count how many consecutive turns you have idled without
performing meaningful work. Each time you wake up, check your watchers or
pending messages. If nothing has changed, increment the idle count and pause
with the next duration in the sequence. When you actually do work — process a
message, act on a watcher firing, deliver a result — reset the count to zero.

**Rationale**: this example reduces repeated idle check-ins. Choose the cap from
the required response time; it is not a guaranteed token saving or delivery bound.

**Trade-off**: polling intervals determine how soon a watcher detects a condition.
Heartbeat pauses suppress check-ins, not delivery of messages or watcher events.
Do not rely on a heartbeat wake as the signal for an awaited event; arrange its
own delivery and choose polling intervals to satisfy the response requirement.

### Monitoring without a model turn on every tick

Use `meiva.schedules.cron` or `every` with a message when recurring work needs
model judgment. For mechanical CI, file, queue or health checks, schedule one
bounded round that sends a message only when action is needed. A bounded
`meiva.shell.run_background` event listener fits short-lived stream waits. Choose
the interval and lifetime from the response requirement, and reuse existing
event delivery or a monitor when it already covers the wait.

Compare the condition relevant to action, not raw readings: disk usage moving
within a healthy range is not a wake trigger; reaching the intervention threshold
is. Keep ordinary samples in a log. A wake message should name the condition,
the relevant evidence, and the durable record to resume from.

When the wait resolves or is cancelled, stop the owned monitor if it is no longer
needed. Keep recurring role monitors while that role remains active. On recovery,
inspect recorded monitor references and current status before replacing them.

### Coordinating a wait with peers

Use the fleet communication contract for milestones, blockers, commitments, and
handoffs. When another agent relies on your acceptance or timing, send that
commitment with the useful update; do not send a preliminary status solely because
you are about to work for a long stretch. Persist intermediate progress in the
task file so recovery does not depend on a sequence of messages.
