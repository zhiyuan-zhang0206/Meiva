# User attention quota: soft reminders from recorded focus

## Context

Earlier work cut the user's context switches by reducing UI noise: unread
markers and quieter rows. The remaining cost is behavioral. The user moves
between agents again and again, often only looking without sending anything, and
sometimes does intense thinking late at night. Like a model's 5-hour and weekly
usage quotas, the user's attention needs a limit the system can see and speak
to.

Constraints from the user:

- Soft reminders only. There is no instant-messaging channel any more.
- Effects must be visible within a day, not after a week of baseline.
- Browsing counts as much as sending.
- The quota is not shown as its own meter. The numbers sit inside Usage.
- An agent must not be told the same thing on every message.
- The feature can be turned off.

## Decision

- The console records what the user looks at. Each change of the agent in view
  and a 5-minute heartbeat while it stays become permanent rows in
  `user_attention_events`. "Looking" means a visible page touched within
  5 minutes with no blur since.
- `base/agents/inbox/attention/model.py` derives looks, switches, glances and quiet-hours time
  from those rows as pure functions. Switches are counted across tabs and
  devices.
- Two mechanisms carry the result, and both exist:
  - **In-band reminder.** When the user writes to an agent while a quota is
    crossed (quiet hours, the 5-hour switch limit, the weekly switch limit),
    the same transaction puts one `attention` system note ahead of the message.
    Each crossing reaches each agent once within its span.
  - **Hourly report.** The built-in `attention-report` schedule sends an hourly
    report to the agents named in the schedule's own setting,
    `attention_report_agents`.
- The Usage panel shows the window's switches, glances, mean look and
  quiet-hours time.
- An explicitly configured `MEIVA_TIMEZONE` defines quiet hours and report days.
  When it is unset, there is no quiet-hours note or hourly report, and Usage
  identifies quiet time as unavailable. The switch windows are elapsed 5-hour
  and 7-day intervals in UTC.
- `attention_reminders_enabled` turns the reminder off. The report stops when
  its schedule is disabled or its list is empty.

## Alternatives rejected

- **Count only sent messages.** This misses the browsing the user described as
  the real worry, and it cannot see a night spent reading.
- **Reuse `frontend_interaction` telemetry.** Those events are sampled,
  rate-capped and expire with the event stream. The quota needs a complete,
  permanent history, so a report can set today against earlier days.
- **Put a status line on every message.** This tells the agent the same facts on
  every turn and disturbs its work. An edge-triggered note per crossing carries
  the same information once.
- **A per-agent opt-in to the report.** Subscribing is the report's concern, not
  the recipient's. One setting on the schedule keeps one owner and needs no
  agent-side configuration.
- **A visible quota meter, a push notification or a hard limit.** The user asked
  for soft reminders only, and has no channel outside the console.
- **A week of baseline before any reminder.** Limits are absolute numbers, so a
  reminder can fire on day one. The report's day-over-day comparison uses the
  message history the database already holds.

## Consequences

- Every human chat message reads up to a week of focus rows inside its delivery
  transaction. The volume is small: one row per change plus one per 5 minutes of
  looking.
- The rows are kept forever and grow without bound at that rate. A future
  retention decision would have to keep enough history for the report's
  seven-day baseline.
- Only the web console reports focus. A client that does not run
  `FocusReporter` is invisible to the switch count, although its messages
  still count.
- Default limits (60 per 5 hours, 600 per week) and quiet hours (00:00–06:00)
  are guesses to be tuned from the Usage numbers.

Superseded in part by: [2026-12-09-attention-stats-without-reminders.md](2026-12-09-attention-stats-without-reminders.md) — the in-band reminder and the switch limits are gone; recording, Usage and the hourly report remain.
