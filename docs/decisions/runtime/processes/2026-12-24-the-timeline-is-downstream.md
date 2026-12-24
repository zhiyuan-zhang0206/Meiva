# The timeline is downstream of turns and settlement

## Context

The timeline shows what an Agent did. Three paths also made it a condition for the work itself:

- A live step that could not be saved ended the harness session. The same write also recorded that
  the turn was still open, so the two could not fail apart.
- A turn, its inputs and its timeline rows were one transaction. A conflict in one row undid the
  settlement, and the inputs counted as uncertain although the record told their outcome.
- A harness switch scanned the timeline for recent exchanges, and one row that could not be read
  refused the switch.

## Decision

1. **The record tables decide, the timeline shows.** `host_projected_turns`, its inputs,
   `host_open_turn` and `host_stopped_input` are written first. No later step reads the timeline to
   decide about an input, a session or a switch.
2. **Showing runs in a savepoint of the settling transaction.** On success both commit at once, as
   before, so clients never see a settled turn without its reply. On failure the savepoint is undone,
   and the same transaction records in `host_timeline_backlog` what is missing.
3. **The backlog names a turn, or holds an item.** The rows of a turn come from its harness record
   again. A note or a live step has no other record, so the backlog keeps the whole item.
4. **The Host catches up at events it already has:** when it starts, after each turn and when a
   session ends. There is no timer. Each turn is repaired in its own transaction, so one that stays
   broken holds up no other.
5. **A repaired turn goes where it belongs.** The note that says it is missing holds its place. Without
   that note, the place is before the first row of the turns that ended after it.
6. **A missing part is visible:** an error in the log, a row in the backlog, and a note on the timeline
   that changes when the turn is shown.
7. **Live steps have one boundary.** `LiveTimeline` catches and logs every error of its own, and the
   lane records the open turn by itself.

A failure to record a turn, an input or the open turn is still an error of the session or of the
settlement. Accepting an input still writes its timeline row in the same transaction, because
"accepted means visible" is a promise to the user.

## Alternatives rejected

- **A separate projector that follows the record tables.** Every reply would then appear in a second
  transaction, and the rows of a turn that is written late would need new rules for `seq`, unread
  state and notifications on the normal path. That is a larger change to protect against a rare
  failure.
- **Catch the errors where the timeline is written.** Without a savepoint a half-written turn stays
  behind, and without the backlog nothing ever completes it.
- **Find missing turns by comparing the tables.** A quiet turn has no reply and may have no step, so
  a turn without rows is not proof that rows are missing.
- **Retry on a timer.** A fault such as a constraint or an unreadable record does not go away by
  itself within seconds. The next turn and the next start are soon enough, and they cost nothing
  while nothing is missing.
- **Keep a copy of the steps and the reply in the backlog of a turn.** The harness record already is
  that copy.

## Consequences

- `agent.db` goes from version 13 to 14 with the table `host_timeline_backlog`. An older release
  refuses a version 14 database.
- A completed turn whose steps or reply cannot be read is settled now. Before, it left a gap and its
  inputs counted as uncertain. The Agent is no longer told to check work that did complete.
- A turn whose record is deleted before it is shown keeps its note, and each catch-up tries it again.
- A reply that is shown late stands above what the user has read since, so it does not make the chat
  unread again. The note about it is what the user sees first.
- The steps of an interrupted turn come only from its live rows. When the whole database cannot be
  written at that moment, not only the timeline, such a step is lost.
- An attached session still replays its events in order through the Bridge, which waits for an event
  that the timeline refuses. This decision does not cover that path.
