# User attention is measured, never nudged

## Context

[The attention quota decision](2026-12-04-user-attention-quota.md) shipped two
mechanisms on top of the recorded focus rows: an in-band reminder that put an
`attention` system note ahead of a user's message once a quota was crossed, and
an hourly report. The user does not want the platform to remind them, through
the agents or otherwise; they want the numbers.

## Decision

- The reminder path is deleted: the note injection on the message route, the
  note text, the quota judgement (`quota_state`, `AttentionReason`, the
  once-per-span bookkeeping), the `attention` `NoteTag`, and the settings that
  only drove it (`MEIVA_ATTENTION_REMINDERS_ENABLED`,
  `MEIVA_ATTENTION_MAX_SWITCHES_5H`, `MEIVA_ATTENTION_MAX_SWITCHES_WEEK`). There
  is no switch to turn it back on.
- Recording and every number stay: focus rows, `summarize`, the Usage panel and
  the hourly report. The report now states raw switch counts for the last 5
  hours and 7 days and no longer sets them against limits or names a "past
  quota" state, since there are no limits.
- Quiet hours stay. They define the quiet-time figure the Usage panel and the
  report show, so they are a measurement setting, not a reminder setting.
  `MEIVA_ATTENTION_QUIET_START_HOUR` / `_END_HOUR` keep their meaning with the
  reminder wording removed. What went with the reminder is only the question
  "is this instant inside quiet hours" (`QuietHours.window_containing`) and the
  unused `quiet_sends` count; the overlap a span has with quiet hours is the
  surviving primitive.

## Alternatives rejected

- **Keep the switch limits as report context.** A limit with no consequence is
  a quota nobody enforces; the report's recipient can compare the raw counts to
  the previous seven days it already receives.
- **Keep an off-by-default reminder switch.** The user asked for no reminders;
  an unused path would keep its text, tests and note tag alive.
- **Drop quiet hours with the reminder.** Late-night looking is a figure the
  user reads in Usage; removing its boundary would remove the figure.

## Consequences

- An `.env` that still sets a removed `MEIVA_ATTENTION_*` key is ignored, not
  rejected, because daemon settings ignore unknown keys.
- Notes the reminder already delivered are deleted from the inbox by a migration, not kept for
  history: they were platform-generated nudges with no value afterwards, and an external
  harness's timeline marker is projected from the inbox row, so the row's deletion removes the
  marker. A native agent keeps the note inside its checkpoint, where a migration cannot reach
  it; that card reads as an unrecognized marker.
