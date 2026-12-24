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
- **It is given up 24 hours after `run_at`**, with the last try at that moment. That covers a laptop closed overnight. A host that was
  itself down for longer still tries once.
- **No new state.** `next_fire_at` moves to the next try and `run_at` stays. The wait and the end of
  the window follow from `run_at`, so a restarted host goes on where it was. The operation key is
  made from `run_at`, so every try has the same key and the target's inbox takes the message once,
  also when only the receipt was lost.
- **A refusal is final.** Sending the same message again cannot help when the target's host refuses
  the message itself or the message is invalid. Delivery names these errors (`MESSAGE_REFUSALS`).
  Everything else may pass, a local file that cannot be written too. "No
  machine hosts the agent" is not final: an agent that is moving or not started looks the same.
- **Starting a one-shot that is over makes it due anew.** When it was delivered, refused or given
  up, or its window has passed, `run_at` becomes the current time. With the old one it would keep a
  key the target has already seen, and an expired window. One that still owes its first fire, also
  after it was stopped by hand, keeps `run_at` and so its key: the target may already have the
  message. The row tells the two apart, because stopping a one-shot by hand clears `last_error`.
- **A one-shot script that is held back has not been tried.** While the runs of an earlier host cannot
  be looked through, no script of that scope starts. Its one-shots stay due, even past the window.
- **Scripts follow the same rule up to their start.** A one-shot script that cannot start, or that
  comes due while a run started by hand is going, is tried again. The run is recorded before its
  process starts and taken back only when the start itself failed. A slot with a record may have
  run and is never run again, also when the host died around the start. Such a
  one-shot is over as a failure, since nothing confirms that it ran, and its owner is told.
- **Every schedule that starts to fail wakes its owner once**, as scripts did, until a success.
  A one-shot tells its owner when it is refused or given up. The owner of
  a machine schedule is the `/mcp` caller that created it; one the release or a user created has
  no one to wake and shows `last_error`.
- **An outage has one name**, taken from what is stored anyway: `run_at` of a one-shot, else the last
  success or, before any, the creation. The notice's key is made from it, so a notice that was sent
  again, also after a restart or a failed write, arrives once. `owner-told.json` in the schedule's
  directory only spares sending it again. A success gives the next outage another name, so nothing
  has to be cleared. The run history keeps the last success for this, and an
  end that could not be written is written again at each tick before the schedule runs again.
- **A one-shot's notice is sent until it is taken.** It has no later failure to report. At its start
  and every five minutes the engine sends the notice of each one-shot that ended in a failure in
  the last seven days and whose owner does not know, with the same key. Seven days outlast a machine
  left off over a holiday weekend and end the search for an owner that no longer exists.

Recurring schedules keep their rule: a failed slot is skipped.

## Alternatives rejected

- **Columns for the attempt count and the next try.** They raise the version of `agent.db` and
  `host.db`, so the release before could not open them, to store what `run_at` already says.
- **Telling from `last_error` whether the owner knows.** A schedule that was failing before this
  change would never be reported, and a notice the owner's inbox did not take would be lost.
- **Retrying recurring fires.** Their next slot is the retry, and a late one could overtake it.

## Consequences

- The release before moved `next_fire_at` of a restarted one-shot but not `run_at`. Such a row that is
  still waiting when the host is updated would keep the key it was delivered under. This lasts only
  for the moment between the start and the next tick, so it is checked by hand at the update.
- A one-shot can arrive up to a day late. A message that is worthless later should say its time.
- A release before this one opens the same databases. It drops a one-shot at its next failure, as it
  always did, and its key differs, so a message whose receipt was lost could arrive twice.
- A one-shot script that a restart, a stop or a move of its agent interrupts is not run again, since
  it may have done part of its work. It ends as a failure and its owner is told. One
  that had already ended keeps its own outcome.
- A host that dies between starting a script and claiming its process leaves that process running,
  as before; it is not started a second time.
- An owner that was told before this change hears once more of a script that still fails. One-shots
  the release before dropped in the last seven days are reported too.
