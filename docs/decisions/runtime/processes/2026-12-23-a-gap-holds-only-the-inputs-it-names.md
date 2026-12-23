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

1. **A gap in one turn names the inputs of that turn.** One damaged checkpoint of the Meiva Harness
   is such a gap: the database still tells which inputs that turn took. A damaged row that says which
   checkpoint took an input is a gap for that input. Damaged usage data is no gap in a turn.
2. **Only a named input is uncertain.** An offered input that a readable record neither closes nor
   names was never read, and the next session gets it.
3. **An uncertain input is settled at once, and the timeline names it**, in one transaction. The stop
   note names the inputs of the turn it is about. The others get one failed item with the number and
   the first words of each message. The user decides whether to send it again. A record that is
   readable later still closes the input, as after a user's stop.
4. **An old gap finds nothing to hold.** The inputs it names are settled, and later ones are not named.
5. **A record that cannot be read at all settles nothing.** It is no evidence about any input. The
   offered inputs that are not settled wait, and one timeline item names them. The Host reads the
   record again when it starts, after each session of the Agent, and before a newer input opens a
   session. Then they are settled or offered. The newer input does not wait for the older ones.
   - This includes the inputs of the turn that was open. A harness reports the start of a turn before
     it reads the input, so an open turn does not prove that it was read. The stop note names such an
     input and says that it may still come.
   - At startup this counts only for the session the previous Host had bound. A session is bound
     before its first input, so without a binding no unreadable record holds anything.

## Rejected

- **Keep uncertain inputs in memory.** The next start decides again, and may run an input that the
  timeline said was not run again. The waiting ones are kept so: the database says that they are not
  settled, and nobody was told that they will not run.
- **Settle every offered input when the record cannot be read.** A command that timed out once would
  cost messages that no session ever read.
- **Offer an uncertain input again.** Its tools may have taken effect.

## Consequences

- The first start after the upgrade offers inputs that were held back without being read. It lists the
  inputs of older killed turns once in one item, also those that an earlier stop note explained.
- A failure to read the record, of any kind, delays messages and loses none. While a session is open
  they wait for its end, because the Host does not read a record as final that is still written.
- The Host reads the record of the harness the Agent has now. A message that waits across a harness
  switch is therefore offered to the new harness, as a new Host did before.
- A waiting input is not stored with its session. A new session of the same harness would release it
  while the older record is still unreadable. The Host resumes the bound session as long as its record
  exists, readable or not, and starts a new one only when the record is gone, which is no gap. So this
  needs a second fault: the record cannot be read, and then disappears for the Host but not for good.
