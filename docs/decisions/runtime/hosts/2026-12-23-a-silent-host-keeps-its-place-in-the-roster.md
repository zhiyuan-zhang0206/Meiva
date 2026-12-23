# A silent Host keeps its place in the roster

## Context

The Host that serves a page asks every other Host for its Agents, all within one four-second
deadline. A Host that is asleep, busy or behind a full network misses it. An open page kept that
Host's rows from its last read, but a page opened or reloaded meanwhile had no last read, so every
conversation of that Host was missing from the sidebar. Phones reload pages often.

## Decision

The serving Host keeps the last roster of each other Host in memory. While a Host does not answer,
its Agents are listed from there: name, place and unread mark, the liveness `unavailable`, and the
time that Host last answered. Everything about activity is dropped when the roster is remembered, so
an Agent nobody can ask never counts as working, and never makes its parent look busy.

An answer always wins over the memory. An Agent that moved is listed by the Host that answers with
it, and a Host that answers without an Agent removes it. A page's own rows win over the memory too,
so an open conversation does not lose its state because of one missed read.

## Alternatives rejected

- **A longer deadline.** The page would wait longer for every read while one Host is asleep, and a
  Host that is off still never answers.
- **The last roster in the browser's storage.** Every browser would hold names of conversations on
  its disk, a new browser would still start empty, and signing out would have to clear them.
- **The last roster on the serving Host's disk.** It would survive a restart, but needs a table, its
  migrations and its clean-up for something the next answer replaces.
- **Showing the last known activity.** A ring would keep turning for as long as a Host is off.

## Consequences

- After the serving Host restarts, a Host that has not answered since is again only named as
  unavailable.
- One roster per other Host stays in memory, without its hidden workers.
- An Agent removed on a silent Host stays listed until that Host answers. Acting on it fails the
  same way as acting on any Agent of an unreachable Host.
