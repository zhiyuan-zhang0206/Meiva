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
- Every change is a revision of its own, and what is read, checked or written for one holds for that
  one alone:
  - A turn is claimed only while no change waits. The lane asks once more in the step that claims it,
    so a change saved while the turn was being prepared goes first.
  - A request is checked against the harness it would run on without holding anything up. If the
    settings or the waiting change are others when it is to be saved, it is checked again.
  - The handoff note is composed when the switch happens, under the revision as its operation key. A
    crash between the note and the switch does not write it twice, and a new letter is a new note.
- Nothing runs on settings that are not stored: the launch configuration is built before and put in
  place after.
- The settings, the waiting change and the reason why it is refused are rows of one database,
  `runtime-overrides.sqlite3`, and everything that is stored for an Agent is replaced in one
  transaction. A change was made, waits or is refused; no crash and no failed write leaves anything
  between these, and a Host that starts has nothing to compare or clean up.
- A reason on the row is final. The change is not judged again, the notice is repeated under the same
  key until it is stored, and turns go on meanwhile. Another change takes the row only after the
  notice is stored; if it cannot be, the request for that change fails.
- A change that is refused when it is due is over. The Agent works on with its present settings and
  is told why by a system notice, which its timeline shows. Only what may pass by itself, a failure to
  store or to close the session, keeps the change and holds the next turn, because the Host could not
  say afterwards what the Agent runs on. A catalogue that cannot be read is no refusal: the switch was
  offered when it was asked for, so it is made.
- One Agent's row stops only that Agent. Settings that cannot be read keep it from starting, with the
  reason in the status: on its birth settings it might run on the wrong harness. A change that cannot
  be read is refused like any other.
- An Agent whose change is not over does not move to another Host. The change is over when its turn
  ends, and carrying it along would add a field that a Host on another release refuses. A move stops
  the Agent's writes and then looks for a change; storing one checks for the stop under the same lock.
  So a change that was answered with success is seen by the move, and one that comes later is refused.
- Only the roster row says that a change waits. Hosts read each other's rows leniently, but the rows
  of the live list strictly: one new field there and a Host on another release refuses the whole
  list. No page shows it yet.

## Alternatives rejected

- **Keeping a refused change and trying it again.** After a self-restart the Agent would take no
  message during its turns for as long as the other harness refuses.
- **A database of its own for the changes**, so that a release without them starts when a Host goes
  back to it. It was built. No transaction covers two files, so each row had to say what the settings
  were before and after it, every write had to come in the right order, and each start had to work out
  from both files what had happened. Three reviews found cases that this got wrong, such as a change
  back to the present settings. Going back is a procedure by hand that already has steps for what
  changed; one more statement there replaces all of it.
- **Within the pin's row**, where the self-restart was kept. A reader of the settings has to know the
  form of the change as well, and a change it cannot read takes the settings with it.
- **A list of waiting changes.** Applying several in order would switch harnesses that nobody wants
  any more and write a handoff note for each.
- **Interrupting the turn.** The user asked for other settings, not to lose work.
- **Holding the next turn until an impossible change is possible.** An Agent would stop working
  because a CLI it does not use was logged out.
- **Waiting in the caller until the turn ends.** A turn can take hours, and the wait would not
  survive a Host restart.

## Consequences

- A turn that runs keeps its settings to the end; there is no way to change them within it.
- The database has version 2. A self-restart that waits in the old place while its Host is updated is
  moved by the migration, with the letter that the older Host has written already.
- A release that knows version 1 refuses the database. Going back takes the statement in the
  [runbook](../../../conventions/runbook.md) (Manual recovery), which gives up the changes that wait and
  keeps the settings.
- Every write named here has a row in `test_change_write_points.py`, which lets it fail with the Host
  going on and with the Host starting again. A new write gets one too.
