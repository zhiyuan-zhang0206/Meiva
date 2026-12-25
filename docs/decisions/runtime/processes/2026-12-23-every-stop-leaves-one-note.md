# Every stop leaves one note, a hard kill included

## Context

A Host restart is meant to leave a System Note that lets the Agent continue. A clean stop that
interrupts the turn first and looks for the interrupted turn afterwards leaves none, because the
turn's end has already removed it. After a hard kill nothing on the path can write one: rule 6 of
the 2026-10-20 restart decision excluded it. The Agent stays idle in the middle of its
work, and the user sees no reason.

## Decision

1. **One rule for every stop.** A turn cut short after it had read its input gets one System Note.
   The rule is the same for all four harnesses, and for a restart, a deploy, a crash and a kill.
   This overturns rule 6 of the earlier decision.
2. **The turn in progress is the fact both paths read.** `host_open_turn` names its inputs. A clean
   stop marks the row with the cause and the time before it interrupts, and a turn whose start is
   read only after that gets a row that is marked already; a start that finds an
   unmarked row marks it as an end without a clean stop. The first cause stands, so a Host killed
   while it stops for a deploy still says deploy.
3. **The input is never replayed.** Its tools may have taken effect. The note names the last recorded
   tool call, says to check before repeating it, and gives the time, because the machine may have
   been off for long. The Agent decides whether the work is still wanted.
4. **A user's stop is final.** The row of a turn the user stopped names no inputs, so neither a clean
   stop nor a kill resumes it. A completed turn has no row.
5. **Three notes in a row, then a visible stop.** The work itself can be what ends the Host. Notes are
   counted since the last completed turn, whatever else was in their batches. The fourth stop writes
   a failed item on the timeline instead, and the Agent waits for a message.
6. **The note opens the next batch.** Messages that arrived during the stop follow it in one turn.

## Rejected

- **Find the interrupted turn in the harness record alone.** A killed Meiva Harness turn has no final
  checkpoint, and the record cannot tell a user's stop from the Host's.
- **Replay the input.** It repeats side effects.
- **Count notes along the chain of one input.** A new message in the same batch starts another chain
  and evades the limit.

## Consequences

- `agent.db` goes from version 9 to 10: `host_open_turn` gains `inbox_ids`, `stop_cause` and
  `stopped_at`. An older release refuses a version 10 database.
- The first deploy of this change is not covered: the Host being replaced does the stopping, and its
  row names no inputs.
- The note reduces repeated side effects and cannot rule them out.
