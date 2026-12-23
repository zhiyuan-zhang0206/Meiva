# A user's stop settles the inputs of its turn

## Context

[Every stop leaves one note](2026-12-23-every-stop-leaves-one-note.md) makes a user's stop final by
removing the inputs from the turn in progress. That prevents the note. It does not prevent the inputs
themselves from being offered again: an input counts as settled only when a projected turn holds it,
and the projection comes from the harness's record. When the Host ends before that record exists, the
next Host finds the input unsettled and starts the stopped work again.

The Host also looked for the turn to stop only in its running turn. While it closes a session, the
harness can report the end of that turn and start another. A stop of the first turn was then refused,
and the Agent was told to resume it.

## Decision

1. **The stop records the inputs of its turn** in `host_stopped_input`, in the transaction that
   accepts the stop. It also ends their messages on the timeline, because no record may ever do it.
   One stop fixes the inputs once: a message that the turn reads afterwards is not stopped with it and
   is offered again when no record holds it.
2. **An input is settled when a projected turn holds it or a stop recorded it.** (Since
   [a gap holds only the inputs it names](2026-12-23-a-gap-holds-only-the-inputs-it-names.md), an
   input whose outcome is uncertain is recorded in the same table.) The lane, the
   recovery of a new Host and the count of waiting inputs at a harness switch read this one rule
   (`invocation/settlement/settled_input.py`).
3. **The record still counts when it arrives.** The projected turn takes the inputs as before and
   gives the timeline its status and steps.
4. **The lane keeps the turn the Host is ending** until the session is closed and settled, also when
   closing it fails first. A stop finds the turn
   there, and the row in the database decides whether it still comes in time.

## Rejected

- **Write an interrupted projected turn at the stop.** The record replaces such a turn cleanly only
  under the same key, and only Codex names that key on its event stream. The key of a Meiva Harness
  turn contains a checkpoint that does not exist yet; Claude Code and Antigravity turns are named from
  their records. Under any other key the inputs already belong to a turn, so the real one is refused:
  its status and steps are lost, and the timeline gets an error in their place. Four special cases
  would be needed:
  - a placeholder key, and a rule that the record's turn takes over from it;
  - a handover input by input, because a record that names fewer inputs than the placeholder is refused;
  - an exception to the rule that an interrupted Meiva Harness turn has a checkpoint;
  - the session's identity at the moment of the stop. The placeholder also counts as the Agent's latest
    turn, which the next session resumes from.
- **Mark the message on the timeline as interrupted.** A message that the harness has read is already
  completed, and a completed item never changes its status.

## Consequences

`agent.db` goes from version 11 to 12. An older release refuses a version 12 database, so going back
needs the copies made before the upgrade. Inputs of turns that were stopped before the upgrade are not
recorded.
