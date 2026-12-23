---
name: schedules
description: "Creates declarative Meiva schedules that wake an agent once, on a cron cadence, or at a fixed interval."
---

# Declarative Schedules

Use `meiva.schedules` inside an agent and `meiva schedules` from a shell.
A schedule delivers a message to an agent once per fire. The host's schedule engine
owns timing and delivery; a schedule you create lives in your own agent database. Choose the trigger, the message, the target
agent and the stopping condition from the request. Reuse existing schedules and
event delivery before creating another monitor.

## Choose a trigger and message

- `at(aware_datetime, ...)`: one fire.
- `cron("0 3 * * *", ...)`: wall-clock cadence; `timezone` (an IANA name) defaults
  to your host's system timezone.
- `every(60, ...)`: fixed interval of at least 30 seconds.
- `message` is required. It wakes `target_agent_id`, which defaults to the
  agent that creates the schedule. That agent owns the schedule. Name any Agent of the
  fleet by UUID or alias; a hidden Agent may have no alias yet, so use its UUID. A
  returned schedule carries `target_agent_uuid` and `target_alias`, which is None for
  an Agent without an alias.

```python
from datetime import datetime, timedelta, timezone
import meiva

reminder = meiva.schedules.at(
    datetime.now(timezone.utc) + timedelta(hours=1),
    name="review-result", message="Review the saved result and resume the task.",
)
check = meiva.schedules.every(
    600, name="check-ci", message="Check CI on the open PR and report only a change.",
)
nightly = meiva.schedules.cron(
    "0 3 * * *", name="nightly-review", message="Review the nightly evidence.",
    target_agent_id=42,
)
```

## One round per wake

The woken turn does one bounded round of work: check the condition, act or
report, and return. Keep progress in ordinary workspace files, such as
`state.json`, so the next wake can resume or skip. For event or threshold work, use an
`every` trigger whose message asks for one check, and report only when action
is needed. Short-lived event-stream waits belong in
`meiva.shell.run_background(..., timeout=...)` instead. Once the work is done and its
result is recorded, disable or cancel the schedule:

```python
import meiva

meiva.schedules.cancel(check.id)
```

## Inspect and control

`meiva.schedules.list()` and `get(id)` return the calling agent's own durable schedule
state.
`enable(id)` resumes future fires; `disable(id)` stops them; `cancel(id)` ends
the schedule; `run_now(id)` delivers its message immediately. An unknown id
raises `LookupError`. Inspect `last_error` and the status before claiming the
work succeeded.

## CLI

Creating a schedule is the SDK's job (`meiva.schedules.at`, `cron` and `every`); the CLI reads
and controls existing ones. `meiva schedules ls` prints each schedule's
key (`host:scope:scope_agent:id`) and the last line of its last error; a failed script run's
error carries the end of what the script printed (its traceback), so `runs` shows the cause. `get`, `start`, `stop`, `run-now`, `runs` and `logs` take that
key, and `delete` removes a schedule. CLI help owns exact flag syntax. On stderr `ls` names
each host it could not reach and each agent whose schedules it could not list, with the reason
(an agent database the first start could not import, or one unreadable now).
Every host lists the release's built-in schedules (`created_by` `release`) disabled; start one
with `meiva schedules start <key>` on the host where it should run. A deleted built-in returns,
disabled, at the host's next start.
After creation, keep the id and read back its trigger, target and next fire.
Apply the user's existing authorization; ask only for unsettled decisions.
