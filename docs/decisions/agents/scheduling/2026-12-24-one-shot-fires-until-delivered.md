# A one-shot schedule is over only once it fired

## Context

[The one-engine decision](2026-12-18-host-schedule-engine.md) said that a refused or failed fire
skips its slot and is not retried, because the next slot fires as usual. An `at` schedule has no
next slot: one unreachable machine at the wrong moment stopped it for good, and only `last_error`
said so. A recurring message schedule could also fail at every slot without anyone being told; only
failing scripts woke their owner.

## Decision

- **A failed one-shot is tried again.** The wait equals the time passed since `run_at`, so it
  doubles, between 30 seconds and 30 minutes. 30 seconds, because a restarting host or a dropped
  connection is back within a minute or two; 30 minutes, so that a returning machine gets its
  message soon, for about two attempts an hour.
- **It is given up 24 hours after `run_at`.** That covers a laptop closed overnight. A host that was
  itself down for longer still tries once.
- **No new state.** `next_fire_at` moves to the next try and `run_at` stays. The wait and the end of
  the window follow from `run_at`, so a restarted host goes on where it was. The operation key is
  made from `run_at`, so every try has the same key and the target's inbox takes the message once,
  also when only the receipt was lost.
- **A refusal is final.** Sending the same message again cannot help when the target's host refuses
  the message itself (`MessageRefusedError`) or it is invalid. Everything else may pass. "No
  machine hosts the agent" is not final: an agent that is moving or not started looks the same.
- **Starting a stopped one-shot whose time has passed makes it due now.** Its `run_at` becomes the
  current time. With the old one it would keep a key the target has already seen, and an expired
  window. Starting one that is still being tried only hurries the next try.
- **Scripts follow the same rule up to their start.** A one-shot script that cannot start, or that
  comes due while a run started by hand is going, is tried again. Once its run is recorded, the
  slot has fired and is never run twice.
- **Every schedule that starts to fail wakes its owner once**, as scripts did, until a success or
  until it is started again. A one-shot tells its owner when it is refused or given up. The owner of
  a machine schedule is the `/mcp` caller that created it; one the release or a user created has
  no one to wake and shows `last_error`. The mark stays in `runs.json` of the schedule's directory.

Recurring schedules keep their rule: a failed slot is skipped.

## Alternatives rejected

- **Columns for the attempt count and the next try.** They raise the version of `agent.db` and
  `host.db`, so the release before could not open them, to store what `run_at` already says.
- **Telling from `last_error` whether the owner knows.** A schedule that was failing before this
  change would never be reported, and a notice the owner's inbox did not take would be lost.
- **Retrying recurring fires.** Their next slot is the retry, and a late one could overtake it.

## Consequences

- A one-shot can arrive up to a day late. A message that is worthless later should say its time.
- A release before this one opens the same databases. It drops a one-shot at its next failure, as it
  always did, and its key differs, so a message whose receipt was lost could arrive twice.
- A one-shot script that a host restart interrupts is still not run again.
