# The timeline is downstream of turns and settlement

## Context

The timeline shows what an Agent did. Four paths also made it a condition for the work itself:

- A live step that could not be saved ended the harness session. The same write also recorded that
  the turn was still open, so the two could not fail apart.
- A turn, its inputs and its timeline rows were one transaction. A conflict in one row undid the
  settlement, and the inputs counted as uncertain although the record told their outcome.
- A harness switch scanned the timeline for recent exchanges, and one row that could not be read
  refused the switch.
- An attached session sends what it did through the Bridge. An item that the timeline refused was
  answered with a 409, and the Bridge sent it again before anything after it, so one bad item held
  up every later turn, receipt and status.

## Decision

1. **The record tables decide, the timeline shows.** `host_projected_turns`, its inputs,
   `host_open_turn` and `host_stopped_input` are written first. No later step reads the timeline to
   decide about an input, a session or a switch.
2. **Showing runs in a savepoint of the settling transaction.** On success both commit at once, as
   before, so clients never see a settled turn without its reply. On failure only the savepoint is
   undone.
3. **The recorded turn says whether it is published.** It is recorded as not published, in the
   transaction that settles it, and is marked once its rows are written. What is missing is
   therefore known without any trace on the timeline, however many later turns are shown. The mark is
   a value of the column `projection_version`, which no release decided anything by. There is no new
   table or column, so an older release can still open the database.
4. **A request to resend a reply is a transaction of its own.** The Host asks for a reply again that
   has no valid marker. That request is an input with its own row, so it can be refused. The turn is
   settled before, and is published only when the request is out too.
5. **The Host catches up between two turns.** It looks after it started, after each turn and when a
   session ends, on a task that no settlement, turn, close or harness switch waits for. It reads the
   turn's harness record again without a transaction. The write is short, and it is given up when a
   turn has begun meanwhile; the end of that turn brings the next look. Each turn has its own
   transaction, so one that stays broken holds up no other. The lane says whether it still adds to a
   row. An open row without that is left over, for example from a turn that could neither be shown
   nor closed, and the look closes it first.
6. **A row that is still open never moves.** To put a row before others gives those a new `rev`.
   Whoever watches a reply appends text to the `rev` they have, so a move under a running reply would
   lose its text. The next turn can already stream when the record of the last one is read. The rows
   that the last turn has are then written, and it stays not published, so the look between two turns
   adds what it lacks. A note says so only when that is the reply.
7. **The Bridge reads its session again from the first turn it did here,** when it starts. The Host
   accepts an item that the timeline refuses. What is shown already does not change. A turn, a receipt
   or a status that cannot be recorded is still refused with a 409.
8. **One rule places a row: before the first row that follows in the record.** Only a row counts that
   names its turn and its session and has its place, so not an input that still waits. A live row
   names both, so the Host finds the rows of the turns that came later, also of the one that runs
   now. One known time of each of two turns orders them, and the order in which the Host recorded
   them does so only without that. The note about a missing part stands for it: it belongs to the
   same turn and is placed by the same rule, and the part takes its place. An input that a turn took
   goes with that turn. One that was settled without a turn stays where it is.
9. **An item of the Bridge names the one before it in the record,** because it arrives alone. The rows
   that follow are those of the same or a later turn that stand after that item. The time of an item
   decides nothing: two can have the same one, or none.
10. **A missing part is visible:** the log has the error, and the note tells the user in one sentence.
   Once the part is shown, clients hide the note.
11. **A notice of the Host has no other record.** When the timeline refuses it, a short note says that
   a notice is missing here. When that is refused too, only the log has it.
12. **Live steps have one boundary.** `LiveTimeline` catches and logs every error of its own, and the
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
  behind.
- **A table that lists what is missing.** It could also keep a whole notice or live step until it can
  be written. But it raises the version of `agent.db`, an older release refuses such a database, and
  the turn itself can say that it is not published.
- **Conclude from the timeline what is missing.** A note can be refused like any other row, and a
  turn without rows can be a quiet one. Every bound on that search, such as the newest turn shown,
  loses a turn that failed before one that did not.
- **Give a running reply its new `rev` when rows move.** The live text is only in memory, so the move,
  the stream buffer and every client would have to change at once. Waiting for the end of the turn
  needs none of that.
- **Let a restarted Bridge begin at the oldest item known to be missing.** That an item is missing is
  known only from a note, which can be refused too. Claude Code and Antigravity already read the
  whole record again when the Bridge starts.
- **Order the items of the Bridge by how they arrive.** With two calls at once, the end of the first
  arrives after the start of the second. A new item would then go before an item that came earlier.
- **Take every open row for a running turn.** A row that nobody could close would then keep the
  timeline from catching up for good.
- **Remove the note once the part is shown.** Clients follow changes by `rev`, and that feed cannot
  say that a row is gone. A client that is open would keep the note until it loads the chat again.
  Teaching the feed, its replay and every client about removed rows is a larger change than one
  hidden source.
- **Retry on a timer.** A fault such as a constraint or an unreadable record does not go away by
  itself within seconds. The next turn and the next start are soon enough, and they cost nothing
  while nothing is missing.

## Consequences

- `agent.db` stays at version 13. An older release shows a repaired note as a folded "Note".
- A repaired note stays in the database as one hidden row.
- A completed turn whose steps or reply cannot be read is settled now. Before, it left a gap and its
  inputs counted as uncertain. The Agent is no longer told to check work that did complete.
- A turn whose record is deleted before it is shown keeps its note, and each catch-up tries it again.
- A reply that is shown late stands above what the user has read since, so it does not make the chat
  unread again. The note about it is what the user sees first.
- The steps of an interrupted turn come only from its live rows, so a step that the timeline refuses
  then is lost, and only the log says so. A completed turn gets its steps from its record.
- A notice that the timeline refuses is not written later, unless what it is about is reported again.
- The Bridge and the Host must be of the same release. A release replaces the Host first and then
  restarts the Bridge. In between, the old Bridge is refused and tries again. It takes no message
  from the queue, so each one arrives once, after the restart.
- An item from the Bridge stays missing until the Bridge starts again.
- A restarted Bridge reads all of a Codex session that the Host has, in pages of 25 turns.
- An Agent that goes from one turn to the next without a pause catches up when its queue is empty.
  Until then, a step that was not shown while its turn ran can be missing, and only the log says so.
- A turn that has ended but is not recorded yet is neither open nor recorded, so the Host does not
  know it as a later one. When two turns end shortly after each other, and the first lacks a step that
  was not shown while it ran, that step can go after the rows of the second. Only the order on the
  timeline is wrong then. To prevent it, the settlement would have to follow what the timeline needs.
- After a return to an older release, turns that are not published stay so until the next update.
