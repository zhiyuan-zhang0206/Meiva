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
replay, and removed when the closed turn is written or the managed harness reports the end. It dates an Agent and counts in the activity
chart. It never shows an Agent as running: that comes from the live harness lane or the Bridge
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
per turn. A projection transaction records inputs and a public reply together.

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

A replay preserves an existing reply item and its timeline sequence. A projected
reply's `created_at` is its record turn's end time, so a turn first projected long
after it ran keeps its original time. Its `started_at` is when the Host saw the first
text for the user, which only the live row knows; the projection keeps it. Live drafts
answer through the session reader.

A turn can also be read first after a later turn already was, for example when an upgrade
teaches the reader a kind of turn that it skipped before. Such a turn is history: its new rows go
directly before the first row of the turns that ended after it, and the user's read position moves
down with the rows it covers. The turn therefore makes no chat unread, notifies nobody, shows no
hidden Agent, and does not ask the Agent to resend a reply. When no later turn was read, the turn
is the newest one and its reply is new. Making room for such a turn rewrites each later row once.

## Entry points

- [Harness session contract](../../../../base/lm/harness/docs/harness.md)
- [Host delivery loop and record scan](../../../../base/lm/harness/docs/host-turn.md)
- [Notification snapshots](notifications.md)
