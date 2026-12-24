# One waiting change per Agent

## Context

`meiva agents configure` answered 409 while the Agent was in a turn, so whoever wanted another model
had to catch the moment between two turns. A switch that the Agent asked for itself was stored and
applied at the end of its turn. The settings of an Agent depended on its turn for one caller and not
for the other, through two code paths.

## Decision

- An Agent has at most one waiting change: the settings to take, and for a harness switch its
  transition and letter. `configure` and `self.restart` both write it, and the lane applies it
  between two turns, before it takes the next input. An idle Agent takes a change at once, through
  the same code.
- What can be judged at once is judged at once: the model and effort against the catalogue, a
  missing thread, a letter without a switch. A refused request leaves the waiting change as it was.
- The last request wins as a whole. It is read on top of the waiting change only in two points: a
  request without a harness means the harness of the next turn, and a switch to the same harness
  stays the same switch, with its letter unless a new one is given.
- The handoff note is composed when the switch happens. Its operation key comes from the moment of
  the request, so a crash between the note and the switch does not write it twice.
- A change that cannot be applied any more does not stop the Agent. It works on with its present
  settings, and the reason is shown next to the waiting settings and logged. A change that cannot be
  stored does hold the next turn, because the Host could not say afterwards what the Agent runs on.

## Alternatives rejected

- **A list of waiting changes.** Applying several in order would switch harnesses that nobody wants
  any more and write a handoff note for each.
- **Interrupting the turn.** The user asked for other settings, not to lose work.
- **Holding the next turn until an impossible change is possible.** An Agent would stop working
  because a CLI it does not use was logged out.
- **Waiting in the caller until the turn ends.** A turn can take hours, and the wait would not
  survive a Host restart.

## Consequences

- A turn that runs keeps its settings to the end; there is no way to change them within it.
- A Host on an older release cannot read a waiting change without a harness switch and refuses to
  start with it. Before going back to one, let `meiva agents ls` show no `after_turn`.
