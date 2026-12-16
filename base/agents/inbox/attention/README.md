# User attention

`base/agents/inbox/attention/` measures how the human user spends attention across agents:
moving between agents over and over, or thinking hard late at night, costs the
user something even when they send nothing. It only measures. The numbers reach
the user in the Usage panel and the agents subscribed to the hourly report; no
agent's message is ever altered or preceded by an attention note, and nothing is
blocked.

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

A host runtime keeps the same facts on its own disk. Focus posts land as spans in
`operator_attention_spans` in `state/host.db`, replicated between peers, and the
operator's chat sends as rows of `user_sends` in `turn-activity.sqlite3`.
`host_store.py` reads both back as the model's events; the host's status summary and
the hourly report use those readers.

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

`summarize` reports these over a window. The report's 5-hour and 7-day switch
counts are `count_switches` over rolling durations measured in UTC.

## Where the numbers go

**Usage panel.** `GET /api/stats/dashboard` returns `attention` (`StatsAttention`)
over the panel's window. The sidebar Status popover shows switches, glances, the
mean look and quiet-hours time under the usage grid. Agent Hosts fall back to the
host system's own time zone when no operator override is configured; when a
snapshot omits `quiet_seconds` (null), the panel shows “—.”

**The hourly report.** The built-in `attention-report` schedule
(`schedules/jobs/attention/`) runs at the top of every hour. It reads the host
runtime's attention data under the home it runs in (`host_store.py`); a home with no
`state/host.db` has nothing to report and sends nothing. It sends the hour's
summary, today so far, the switch counts of the last 5 hours and 7 days and the
median of the previous seven days to every agent in `attention_report_agents`, such as a PMO or wellbeing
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
| `MEIVA_ATTENTION_QUIET_START_HOUR` / `_END_HOUR` | `0` / `6` | Quiet hours in the cluster timezone, as local hours. They define the quiet-time figure in Usage and in the report. The window may cross midnight. Equal hours mean no quiet hours. |
| `MEIVA_ATTENTION_REPORT_AGENTS` | empty | Comma-separated agent ids that receive the hourly report. |

To stop the report entirely, disable the `attention-report` schedule.
