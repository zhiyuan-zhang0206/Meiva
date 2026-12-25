# Managed harness session projection

The host delivers ordered inputs from `host_inbox` and runs one reader for each
resident harness session. The reader observes turns started by an input and turns
started by the harness while the inbox is idle. The selected live turn ID is
ephemeral. Its generation and native turn ID apply to the adapter currently writing
that session.

The durable source of a turn is Claude's project record, a Codex rollout, the
Antigravity transcript and its input-link ledger, or a sealed Meiva Harness
checkpoint. Terminal and compaction events wake the projector. The projector
validates the record identity and writes `host_projected_turns`. When a writer has
exited, startup and close also project interrupted spans whose input attribution
survived.

A record gap names the inputs whose turn it covers. Such an input may have been worked on. Once its turn or its session is
over, it is settled without a turn (`host_stopped_input`), and the timeline names it: in the stop
note of its turn, or in one item that lists such inputs. It is not offered again. Other inputs
continue: those that the record does not hold are offered to the next session.

A record that cannot be read at all is no evidence about any input. The offered inputs that are not
settled then wait, also those of the open turn, one timeline item names them, and newer inputs are
delivered. The Host decides
about them when it can read the record: at its next start, after each session, and before a newer
input opens one. At startup, an unreadable record counts only for the session that the previous Host
had bound, because it handed its last inputs to no other.

## Attached sessions

An attached Claude Code, Codex, or Antigravity session writes the same record from its
[Bridge events](../host_runtime/interactions/bridge_daemon/turns.py), with harness origin and no
input links. Codex reports the start and end of each turn. The other two report neither, so a turn
is the `provider_turn_id` of its record items; it closes when the next turn begins, or as
`completed` on an `idle` status and `interrupted` on an `unavailable` one. A closed turn is never
reopened: a resent event only extends its time span. No status note is added, since the timeline
already is the provider's record.

## The turn in progress

`host_open_turn` holds at most one row, written by the managed delivery lane and by the Bridge
replay, and removed when the closed turn is written or the managed harness reports the end. Either
one names the turn with its session, as a harness can count its turns anew in each. No time decides:
the next turn can open before the record of the last one is read. The row dates an Agent and counts
in the activity chart. It never shows an Agent as running: that comes from the live harness lane or the Bridge
status.

## Durable storage

Each turn has a canonical key derived from its harness, session, and record turn
identity, with the final checkpoint ID for Meiva Harness. The table records origin,
status, and any reply item. A quiet turn can have zero input links and no reply.
An input-origin turn requires its ordered input links. A harness-origin
turn can acquire links when the harness absorbs an offered batch.

`host_delivery_batch` stores the ordered inbox IDs under the deterministic batch
key before an input is offered. The record projector resolves these keys and the
original inbox operation IDs through one membership resolver.
`host_projected_turn_inputs` allows one turn per inbox ID and one current ordinal
per turn. A projection transaction records the turn and its inputs, and then shows them.
`projection_version` 3 marks a turn that is not published yet; 1 and 2 mean that it is.

## The timeline is downstream

`host_projected_turns`, `host_projected_turn_inputs`, `host_open_turn` and `host_stopped_input` say
what happened. `timeline_items` only shows it, and no turn, settlement or harness switch depends on
what it holds or on whether it can be written
([decision](../../../../docs/decisions/runtime/processes/2026-12-24-the-timeline-is-downstream.md)).

- **Settlement.** Every write that shows something goes through `show` in
  [`timeline_display.py`](../settlement/timeline_display.py). It runs in a savepoint of the
  transaction that settles. When it fails, only the rows are undone, with their `seq` and `rev`.
  An error that ends the whole transaction, such as a full disk, still fails the settlement.
- **What is missing.** The log has the error, and a note `<id>:not-shown` with the source
  `status:failed` takes the place of what was refused, with the turn it belongs to. A turn whose record cannot be read is settled and noted too. The note is only for the reader: the
  turn itself is recorded as not published until its rows are written, and `unpublished_turns` reads
  that. A notice of the Host is recorded nowhere else, so a short note says that one
  is missing, and it is not written later.
- **Asking for a reply again.** A reply without a valid marker is asked for again in a transaction of
  its own, after the turn is settled. The turn is published when that request is out too.
- **Catching up.** The lane looks for unpublished turns after it started, after each turn and when a
  session ends, on a task of its own that nothing waits for. It reads such a turn again from the
  record of the harness that ran it, which need not be the current one. It writes the rows where the
  note is, in one short transaction, and only while no turn runs and the lane adds to no row
  (`AgentLane.publishing`): rows that move get a new `rev`, and a running reply appends to the one it
  has. A row that is still open then was left over, and is closed first. Writing the same rows again
  changes no `rev`. Clients get the rows as any other change after their last `rev`. The note then gets the
  source `now_shown`, which clients hide, because the change feed cannot remove a row.
- **Attached sessions.** The Bridge's events follow the same rule: the turn, the receipt of an input
  and the status are recorded or refused with a 409, and an item that the timeline refuses is
  accepted and noted. `read_from_turn_id` names the first turn of the session that the Host
  recorded, and a Bridge that starts sends everything from there again. An item says which one it
  `follows` in the record, and a new row goes there, whatever its time and whenever it arrives.
  There is one rule for this: before the first row that follows in the record, where the note about
  a missing item counts as its row. The item itself takes the place of its own note.
- **Live steps.** [`LiveTimeline`](../host_runtime/serve/delivery_loop/live_timeline.py) shows a running turn. None
  of its errors reaches the session, and it returns nothing that the lane could decide by. The lane
  itself records the open turn.
- **Reading back.** A handoff and the start of a session quote the recent conversation. A row that
  cannot be read is left out and logged, and the handoff says how many are.

An input that is accepted and its row on the timeline are still one transaction, so whatever the
Host accepted is visible.

A closed projected turn owns its inputs. A later record read can split one delivered
batch across several record turns, for example when the harness records a steered
input as a new turn. The projector then treats the record turn as already projected:
its own closed turn naming a subset of the recorded inputs, or a new record turn
whose every input already belongs to a closed turn, is not new evidence and records
no gap. A closed turn whose status, result or origin differs, or whose record names
an input the projection never linked, still records a gap, and so does a new record
turn that mixes unowned inputs with inputs another turn owns.

An interrupted turn is not final: its session can still go on with it. Every read of the record
brings it again, and the projector writes it only when the record says something else about it than
the stored turn. An unchanged record therefore writes no timeline row.

A record tells that a turn ended with an error, not what caused the error. A harness that is cut off
can record one just as for a failure of its provider. So the Host decides by its own record
(`settled_turn` in `settlement/delivery_projection.py`): a turn whose inputs the stopped
`host_open_turn` names still ran when the stop began, and one whose inputs are all in
`host_stopped_input` still ran when the user stopped it. Both are stored as `interrupted` even when the
record says `failed`, and stay so when the same record is read again. A turn whose end the Host had seen
or stored before the stop is in neither, and keeps its failure.

This needs the row before the record is read. The Host can hand over an input, stop, and only then
read the event that says its turn began. That turn's row is marked as stopped from the start. No live
read of the record runs while the session is being closed, except for a turn whose end the session has
just reported: the close waits for one that began before, and reads the record itself after the last event.

A replay preserves an existing reply item and its timeline sequence. A projected
reply's `created_at` is its record turn's end time, so a turn first projected long
after it ran keeps its original time. Its `started_at` is when the Host saw the first
text for the user, which only the live row knows; the projection keeps it. Live drafts
answer through the session reader.

A turn can also be read first after a later turn already was, for example when an upgrade
teaches the reader a kind of turn that it skipped before. Such a turn is history: its new rows go
directly before the first row of the turns that came after it, also of one that runs now
(`first_row_of`), and the user's read position moves down with the rows it covers. The turn therefore makes no chat unread, notifies nobody, shows no
hidden Agent, and does not ask the Agent to resend a reply. When no later turn was read, the turn
is the newest one and its reply is new. Making room for such a turn rewrites each later row once.

A row that is still open does not move, because whoever watches it appends to the `rev` they have.
When the next turn already streams, the projection therefore writes only the rows that the turn has
from when it ran. The turn stays unpublished, and the catch-up between two turns adds the others. A
note says so only when the reply is one of them.

## Entry points

- [Harness session contract](../../../../base/lm/harness/docs/harness.md)
- [Host delivery loop and record scan](../../../../base/lm/harness/docs/host-turn.md)
- [Notification snapshots](notifications.md)
