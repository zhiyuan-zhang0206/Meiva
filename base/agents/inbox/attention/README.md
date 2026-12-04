# User attention

`base/agents/inbox/attention/` measures how the human user spends attention across agents and
turns crossings of their own limits into soft reminders. It is the attention
counterpart of a model's 5-hour and weekly usage quotas: moving between agents
over and over, or thinking hard late at night, costs the user something even
when they send nothing. The platform never blocks anything. It states facts and
lets an agent suggest a gentler pace.

## What is recorded

The web console's home page mounts `FocusReporter`
(`ui/web/src/lib/focus/focus-reporter.tsx`). It posts
`POST /api/attention/focus` with a per-tab `client_id` and the agent in view, or
null when the user is not looking at one. The user counts as looking while the
page is visible and was touched within 5 minutes (pointer, key, wheel or touch)
with no window blur since (`ui/web/src/lib/focus/focus-plan.ts`). The reporter:

- posts whenever the agent in view changes;
- repeats the post every `HEARTBEAT_SECONDS` while the agent stays in view, so a
  stream the browser stops (a closed lid, a killed tab) ends on the server by
  itself one stale interval later;
- sends a null by beacon from inside the hide event when the page hides, because
  the page may never render again, and by fetch when the home page unmounts;
- sends a null only to end a look the server has open, and drops a failed post,
  because the next change or heartbeat says the same thing.

A blur ends a look at once on a desktop browser. An app shell whose web view
never reports focus still counts the reader's touches, so the reporter never
asks the page whether it has focus.

Each post is one row in `user_attention_events`, stamped with the gateway clock. Rows are kept permanently. There is no retention job, so a report can
always set a day against the days before it. Deleting an agent deletes its rows.

The user's own sends are not recorded twice. `store.read_user_sends` reads the
`kind = 'chat' AND source = 'user'` rows of `inbound_messages` through a partial
index on `created_at`.

## How rows become numbers

`model.py` holds every decision as a pure function. Nothing in it reads a clock,
a database or a setting.

| Term | Meaning |
|---|---|
| look (`Segment`) | One client's span on one agent. It ends at the next change, or `STALE_AFTER` (one heartbeat plus a minute) after the last row when the stream goes silent, for example a closed lid. |
| switch | A look that starts on a different agent from the look before it (across all tabs and devices: the user is one person), at most `SWITCH_GAP` (10 minutes) after that look ended. A return after a longer break is a fresh start, not a switch. |
| glance | A look shorter than `GLANCE` (30 seconds). |
| look without a message | A look during which the user sent that agent nothing. |
| quiet time | Time spent looking during quiet hours in the explicitly configured cluster time zone. |

`summarize` reports these over a window. `quota_state` measures one instant and
names each crossed quota (`AttentionReason`):

- `quiet_hours`: the instant falls inside the quiet hours;
- `switches_5h`: more switches in the last 5 hours than the 5-hour limit;
- `switches_week`: more switches in the last 7 days than the weekly limit.

The 5-hour and 7-day windows are rolling durations measured in UTC.

## Where the numbers go

**Usage panel.** `GET /api/stats/dashboard` returns `attention` (`StatsAttention`)
over the panel's window. The sidebar Status popover shows switches, glances, the
mean look and quiet-hours time under the usage grid. If `MEIVA_TIMEZONE` is unset,
the quiet-hours value is null and the panel shows “Time zone unset.”

**The reminder that rides along with a message.** When the user sends an agent a
chat message (`gateway/agents/state.py`, human provenance only), the same
transaction calls `store.remind_if_due` before it inserts the chat. For keyed
messages it takes the transaction's key lock and checks for the winning chat
first. A replay joins the existing delivery without writing another note.
If a quota is
crossed and this agent has not yet heard about that crossing, it first inserts a
`system_note` with `note_tag = "attention"` from `system:attention`.

- The agent claims the note together with the message, so the note wakes no turn
  of its own.
- The note's payload lists the reasons it covered (`attention_reasons`).
- An agent hears about each reason at most once within that reason's span: the
  current quiet-hours window, the last 5 hours, or the last 7 days.
- Without an explicit `MEIVA_TIMEZONE`, only the rolling switch limits can trigger a note.
- An agent the user does not write to hears nothing.

The note asks for one brief suggestion in the reply and none after it.

**The hourly report.** The built-in `attention-report` schedule
(`schedules/jobs/attention/`) runs at the top of every hour. It sends the hour's
summary, today so far, the switch limits and the median of the previous seven
days to every agent in `attention_report_agents`, such as a PMO or wellbeing
agent. Subscription belongs to the schedule's setting, not to the agents. An
empty list, an unset `MEIVA_TIMEZONE`, or an hour with no activity sends nothing, and a recipient that cannot
be reached fails the round after the others were served.

## Settings

The time zone comes from the cluster's explicit `MEIVA_TIMEZONE` setting. The report's
calendar day and the previous seven daily buckets use the same setting as quiet hours.

The remaining fields are cluster-wide `DaemonSettings` fields
(`base/config/domains/daemon/attention_fields.py`).

| Setting | Default | Meaning |
|---|---|---|
| `MEIVA_ATTENTION_REMINDERS_ENABLED` | `true` | Turns the in-message reminder on or off. Recording, the Usage numbers and the report are unaffected. |
| `MEIVA_ATTENTION_QUIET_START_HOUR` / `_END_HOUR` | `0` / `6` | Quiet hours in the cluster timezone, as local hours. The window may cross midnight. Equal hours mean no quiet hours. |
| `MEIVA_ATTENTION_MAX_SWITCHES_5H` | `60` | Switches allowed in any 5 hours before a reminder. |
| `MEIVA_ATTENTION_MAX_SWITCHES_WEEK` | `600` | Switches allowed in any 7 days before a reminder. |
| `MEIVA_ATTENTION_REPORT_AGENTS` | empty | Comma-separated agent ids that receive the hourly report. |

To stop the report entirely, disable the `attention-report` schedule.
