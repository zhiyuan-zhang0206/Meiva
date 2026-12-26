---
name: schedules
description: "Creates, lists, inspects, controls, and deletes Meiva schedules (script or agent wakeups on at/cron/every triggers). Use when setting up or managing schedules, checking runs/logs, or enabling/disabling/stopping recurring or one-shot jobs."
---

# Declarative Schedules

Use `meiva.schedules` inside an agent and `meiva schedules` from a shell.
Each fire runs a script or delivers a message to an agent. The host's schedule engine
owns timing, delivery and the script's process; a schedule you create lives in your own agent
database. Choose the trigger, script or message, and the stopping condition from the
request. Reuse existing schedules and event delivery before creating another monitor.

## Script or message

Pass exactly one of `script` and `message`.

- **`script`** when code can tell whether there is anything to do: polling a feed, a threshold,
  a finished job. The script runs without a turn and costs no tokens. It wakes an agent only
  when it calls `meiva.agents.send_message`.
- **`message`** when every fire needs an agent's judgment: a reminder, a nightly review.

Wake yourself only on new content:

```python
import meiva

poll = meiva.schedules.every(300, name="watch-feed", script=r'''
from pathlib import Path
import urllib.request
import meiva

latest = urllib.request.urlopen("https://example.com/feed", timeout=30).read().decode()
seen = Path("seen.txt")
if not seen.exists() or seen.read_text() != latest:
    meiva.agents.send_message(meiva.self.AGENT_ID, f"New feed content:\n{latest[:2000]}")
    seen.write_text(latest)
''')
```

## Choose a trigger

- `at(aware_datetime, ...)`: one fire. If it fails, it is tried again for 24 hours after its time,
  at most 30 minutes apart, and arrives once. Until then `last_error` says why and when the next
  try is.
- `cron("0 3 * * *", ...)`: wall-clock cadence; `timezone` (an IANA name) defaults
  to your host's system timezone.
- `every(60, ...)`: fixed interval of at least 30 seconds.

The agent that creates a schedule owns it. A `message` wakes `target_agent_id`, which
defaults to the owner. Name any Agent of the fleet by UUID or alias; a hidden Agent may have
no alias yet, so use its UUID. A returned schedule carries `target_agent_uuid` and
`target_alias`, which is None for an Agent without an alias. A `script` takes no
`target_agent_id`: it names its targets in its own `send_message` calls.

```python
from datetime import datetime, timedelta, timezone
import meiva

reminder = meiva.schedules.at(
    datetime.now(timezone.utc) + timedelta(hours=1),
    name="review-result", message="Review the saved result and resume the task.",
)
check = meiva.schedules.every(
    3600, name="tidy-notes", message="Review today's notes and fix what is out of date.",
)
nightly = meiva.schedules.cron(
    "0 3 * * *", name="nightly-review", message="Review the nightly evidence.",
    target_agent_id=42,
)
```

## Writing a script

A script does one bounded round and exits 0: no `while True`, no sleeping until the next fire.

- It runs in `schedules/<id>/` of your workspace, as `run.py`. Files it writes there stay for the
  next round: keep the baseline and what was already reported in them. Send first and save the
  state after, so a failed send is tried again. `latest.log` holds the output of the last run.
- It calls `meiva.*` as you. Its messages arrive as a fire of your schedule, not from the user.
  `send_message` takes no `operation_key` or `delivery` there. `MEIVA_SCHEDULE_ID` and
  `MEIVA_SCHEDULED_FOR` name the schedule and the slot.
- If the script's last top-level `def run` can be called with zero arguments (e.g.
  `def run() -> ScheduleRunResult:` or `def run(opt=1) -> ScheduleRunResult:`), it runs as the
  structured schedule entrypoint and must synchronously return a `ScheduleRunResult`. A top-level
  helper with required parameters (such as `def run(a, b)` or `def run(*, cmd)`) is not treated as
  an entrypoint; the script executes as a normal `__main__` script.
- `timeout_seconds` ends a run that takes too long. A slot that comes while the previous run is
  still going is skipped. After an outage the script runs once, not once per missed slot.
- Let errors raise. When the script starts to fail (it cannot start, times out or exits with an
  error) you are woken once with the end of its output, and not again until a run succeeds. If the
  script also reports its own failure before it raises, you get both.
- When the work is done, the script can end its own schedule:
  `meiva.schedules.cancel(int(os.environ["MEIVA_SCHEDULE_ID"]))`.

## One round per wake

The woken turn does one bounded round of work: check the condition, act or
report, and return. Keep progress in ordinary workspace files, such as
`state.json`, so the next wake can resume or skip. For event or threshold work, use a
`script`. Short-lived event-stream waits belong in
`meiva.shell.run_background(..., timeout=...)` instead. Once the work is done and its
result is recorded, disable or cancel the schedule:

```python
import meiva

meiva.schedules.cancel(poll.id)
```

## Inspect and control

`meiva.schedules.list()` and `get(id)` return the calling agent's own durable schedule
state. `enable(id)` resumes future fires; `disable(id)` stops them; `cancel(id)` ends
the schedule; `run_now(id)` runs the script or delivers the message immediately. An unknown id
raises `LookupError`. When a schedule of yours starts to fail, or a one-shot is refused or given up,
you are woken once; `enable(id)` sends a one-shot that is over again at once. Inspect `last_error` and the status before claiming the
work succeeded; for a script also read `schedules/<id>/latest.log`.

## CLI

Creating your own schedule uses the `meiva.schedules` SDK (`at`, `cron`, and `every`);
cross-host inspection and operations use the `meiva schedules` CLI (run `meiva schedules --help`
for exact flag syntax). `meiva schedules ls` hides `completed` and `cancelled` rows by default
(`--all` includes them) and prints tab-separated `key` (`host:scope:scope_agent:id`), `owner`,
`name`, `trigger`, `enabled`, `status`, `next`, and the last line of `last_error`. Pass `--json`
to `ls`, `get`, `runs`, or `logs` for structured JSON output (for `ls --json`, the full
`HostSchedulesSnapshot` including `scope_alias`, `description`, `action`, trigger fields, and
`last_error`). A failed script run's error carries the end of what the script printed (its
traceback), so `runs` shows the cause. `get`, `start`, `stop`, `run-now`, `runs`, `logs`, and
`delete` take the schedule key from `ls`. On stderr `ls` names each host it could not reach and
each agent whose schedules it could not list, with the reason (an agent database the first start
could not import, or one unreadable now).
Every host lists the release's built-in schedules (`created_by` `release`) disabled; start one
with `meiva schedules start <key>` on the host where it should run. A deleted built-in returns,
disabled, at the host's next start.
After creation, keep the id and read back its trigger, target and next fire.
Apply the user's existing authorization; ask only for unsettled decisions.
