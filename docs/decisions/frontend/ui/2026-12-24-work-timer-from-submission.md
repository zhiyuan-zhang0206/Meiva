# The work timer counts from the submitted message

## Context

[Elapsed Timers](../../2026-12-04-runtime-protocol-time-and-turns.md#6-elapsed-timers-definition-a-proposed-2026-11-21-confirmed-2026-12-04)
measured a work block by its steps: from the first step's start to the last step's end. A reader
waits longer than that: a message can queue, the harness starts, and the model thinks before the
first step. "Working for 6s" could therefore settle to "Worked for 1s". On 2026-12-24 the user
defined the time as counted from the moment the message was submitted.

## Decision

A work block has one start and one end. "Working for" and "Worked for" use the same start, and
nothing in between is subtracted.

- **Start.** When the message that started the block's first work was submitted: the time the Host
  received it. This holds for the user, another Agent and a schedule. Time in the queue counts.
  - Of messages that were read together, the first counts. A message that was read before the next
    one was submitted, and got neither work nor a reply, does not.
  - A block that goes on after a reply of the same turn starts when that reply was complete. A
    message that arrived in between starts the block instead, from its own submission, even when
    that overlaps the block above.
- **End.** When the next reply began to appear, or the end of the last item when no reply follows.
- Both come from times the Host recorded, so a reload, another device and an old conversation show
  the same number. The Host keeps the time a reply's first text appeared as the `started_at` of its
  row; before, the end of the turn overwrote it.

Unchanged from 2026-12-04: a block that spans several turns without a visible reply does not split,
and its time includes the waits between them. Active segments are not summed. The duration of a
single step is still its own start to its own end.

## Alternatives rejected

- **Keep the steps' span for "Worked for".** The number drops when the work settles.
- **Let the page remember the last number it showed.** A reload or another device would show a
  different one.
- **Sum the turns of a block and leave out the waits.** This is the active-segment sum that the
  2026-12-04 decision removed; a block would no longer show elapsed time.

## Consequences

- A reply that nobody saw begin has no `started_at`: rows written before this change, and replies
  read only from a record. Its completion time stands in, so an old block also counts the time its
  reply took to stream.
- The submission is the time the Host received the message. A message sent over a slow connection
  counts from its arrival.
- Two blocks of one turn can overlap by the time a message waited.
