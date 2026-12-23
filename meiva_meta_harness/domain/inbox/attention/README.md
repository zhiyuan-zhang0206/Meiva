# User attention

`meiva_meta_harness/domain/inbox/attention/` measures how the human user spends attention across agents:
moving between agents over and over, or thinking hard late at night, costs the
user something even when they send nothing. It only measures. The numbers reach
the user in the Usage panel; no
agent's message is ever altered or preceded by an attention note, and nothing is
blocked.

## What is recorded

The web console's home page mounts `FocusReporter`
(`ui/web/src/lib/focus/focus-reporter.tsx`). It posts
`POST /api/attention/focus` with a per-tab `client_id` and the UUID of the agent in view, or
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

Focus posts land as spans in `user_attention_spans` in the accepting Host's
`state/host.db` and the user's chat sends as rows of `user_sends` in
`turn-activity.sqlite3`. Both name the Agent by UUID; an alias is only its display
number. The accepting host records each new inbox acceptance once. Both records
are kept; a status read selects its window through an index.
`host_store.py` reads both sources for the host's status summary.

## How rows become numbers

`model.py` holds every decision as a pure function. Nothing in it reads a clock,
a database or a setting.

| Term | Meaning |
|---|---|
| look (`Segment`) | One client's span on one agent. It ends at the next change, or `STALE_AFTER` (one heartbeat plus a minute) after the last row when the stream goes silent, for example a closed lid. |
| switch | A look that starts on a different agent from the look before it (across all tabs and devices: the user is one person), at most `SWITCH_GAP` (10 minutes) after that look ended. A return after a longer break is a fresh start, not a switch. |
| glance | A look shorter than `GLANCE` (30 seconds). |
| look without a message | A look during which the user sent that agent nothing. |
| quiet time | Time spent looking during the default quiet hours (00:00–06:00) in the host system time zone. |

`summarize` reports these over a window; `count_switches` counts switches over a rolling
duration measured in UTC.

## Where the numbers go

**Usage panel.** The status usage read (`STATUS_USAGE`) returns `attention`
(`HostAttentionSummary`) over the panel's window. The sidebar Status popover shows switches,
glances, the mean look and quiet-hours time under the usage grid. Agent Hosts use the host
system's own time zone; when a snapshot omits `quiet_seconds` (null), the panel
shows “—.”

Quiet hours are the fixed default 00:00–06:00, measured in the host system time
zone; there is no stored user setting.
