# A record gap holds only the inputs it names

## Context

An input that was handed to a harness is offered again only when the harness never read it, because a
second run repeats side effects. The record decides. When a part of it cannot be used, the Host kept
one bit, "the record has a gap", and held back every input that was not settled, in memory and
without a word on the timeline.

A turn of the Meiva Harness that was killed has no final checkpoint, now or later, so its record has
such a gap for good. After one hard kill every later start held back every unsettled input of that
Agent. The user saw a message that never got an answer.

## Decision

1. **A gap says which inputs it covers.** A gap in one turn names the inputs of that turn. A record
   that cannot be read at all covers every input its session may hold. One damaged checkpoint of the
   Meiva Harness is a gap in one turn: the database still tells which inputs that turn took.
2. **Only a covered input is uncertain.** An offered input that the record neither closes nor covers
   was never read, and the next session gets it.
3. **An uncertain input is settled at once, and the timeline names it**, in one transaction. The stop
   note names the inputs of the turn it is about. The others get one failed item with the number and
   the first words of each message. The user decides whether to send it again. A record that is
   readable later still closes the input, as after a user's stop.
4. **An old gap finds nothing to hold.** The inputs it names are settled, and later ones are not named.
   A whole record counts at startup only for the session the previous Host had bound. A session is
   bound before its first input, so without a binding no record counts as a whole.

## Rejected

- **Keep the held inputs in memory.** The next start decides again, and may run an input that the
  timeline said was not run again.
- **Remember which gaps were shown and ignore them.** A record that is still unreadable also covers the
  inputs handed over since, and those are uncertain.
- **Offer an uncertain input again.** Its tools may have taken effect.

## Consequences

- The first start after the upgrade offers inputs that were held back without being read. It lists the
  inputs of older killed turns once in one item, also those that an earlier stop note explained.
- A transient failure to read the record costs a message its automatic retry, and says so. Before, the
  message waited silently for the next Host.
