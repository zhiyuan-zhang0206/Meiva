# An agent's schedule can run a script again

## Context

[The one-engine decision](2026-12-18-host-schedule-engine.md) removed `script=` from
`meiva.schedules`: an agent's schedule could only deliver a message, and only the machine's own
schedules ran scripts. An agent that polls for something had to be woken at every slot to find
that nothing had changed, and each of those turns costs tokens.

The user asked for the script form back, in its old format. The script runs first and decides
whether anyone is woken.

## Decision

This reverses three statements of the 12-18 decision: that an `AgentSchedule` only delivers a
message, that `meiva.schedules.*` has no `script`, and, for an agent's runs, that there is no file
beside the log. Its one engine, triggers, catch-up and overrun rules stay as they are.

- **The call.** `at`, `cron` and `every` take exactly one of `script` and `message`. A script is
  plain Python that may `import meiva`.
- **Storage.** The row stays in the owner's `agent.db`, whose `schedules` table already has the
  `script` action. No schema changes, so an older release still opens the database.
- **Directory.** `<workspace>/schedules/<id>/`, as before: `run.py`, `latest.log` and whatever the
  script keeps. It is computed from the workspace the agent is registered with at that moment and
  is stored nowhere. Machine schedules keep their directory and use the same file name, `run.py`.
- **Run records.** The engine has one interface for them, `RunRecords`. The machine's runs stay
  rows of `schedule_runs` in `host.db`. An agent's are `runs.json` in the schedule's directory:
  `schedule_runs` has no owner column, and the file moves with the agent. An agent can write that
  file, so a missing or damaged one reads as no history and the schedule goes on. One that cannot be
  read at the moment is neither: the agent's scripts wait until it can.
- **Which process a run is.** Each run writes `run-claim.json`: the machine, the pid and the
  process's birth. A restarted host ends a left-over process only if all three match. A pid alone
  may belong to another program after a reboot. This holds for the machine's runs too. A claim that
  is damaged holds its schedule until someone removes the file, and `schedules` says so.
- **Identity.** A script runs with its owner's authority. Its `send_message` is a schedule message
  from the owner under the key `schedule:<owner>:<id>:<slot>:<random>`, so the receiver is told
  which agent's schedule sent it. Other SDK calls are calls of the owner. The host still accepts
  only a process it started, and only while that run lasts.
- **Failures.** A script that does not start, runs past its time or exits with an error wakes its
  owner once. The next notice comes only after a run succeeded. The mark is in `runs.json`, not
  derived from `last_error`, which also holds overruns and what another release wrote there. An
  interrupted run and a skipped slot are no failures. A script that reports its own failure and
  then raises still causes the one general notice.
- **Moves.** The host ends the agent's running scripts before it freezes the agent. The schedule
  and its directory move with the workspace and go on at the target. Hiding an agent changes
  nothing.
- **Who can create one.** Only an agent's own process on the host, through the SDK. A script is
  arbitrary code, so the `/mcp` contract has no `script` field and refuses unknown ones, and the
  web has no route that creates a schedule. `/mcp` is not shown script text either.

Of the old parameters, these stay out:

- `owner_agent_id`: a schedule belongs to the agent that creates it.
- `on_owner_terminate`: agents are no longer terminated; there is no such moment.
- `machine`: a schedule runs where its owner is and moves with it.

## Alternatives rejected

- **A row in `host.db` that names the agent.** It would not move with the agent, and its ids and
  run rows would mix with the machine's.
- **An owner column in `schedule_runs`.** It raises the version of `host.db`, and the release in
  production then refuses to start on that database.
- **Waking the owner at every failed run.** A broken poll every five minutes would cost more than
  the turns the script saves.

## Consequences

- Rolling back to a release before this one is safe but stops the scripts. The old engine refuses
  each fire, says so in `last_error` and moves to the next slot. Recurring schedules go on after
  an upgrade; a one-shot that came due meanwhile is used up.
- After an outage a script schedule runs once, for the latest slot it missed, like any schedule.

Extended on 2026-12-25: [unified script schedules with `ScheduleRunResult`](2026-12-25-unified-script-schedules.md).
