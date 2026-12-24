# The Agent registry holds its own entries in memory

## Context

A running Host needs the registry entry of an Agent all the time: for its label, its parent, its
workspace, its settings. The rows are in `host.db`. Beside them the Host had three copies in memory,
each for its own readers: the entries, the workspaces, and the identities of Agents below another
one. Whoever changed a row had to know every copy that showed the change, and some did not:

- An Agent that arrived by a move was missing from two of the copies. An inactive one could then not
  move on until the Host restarted.
- Nesting an Agent under another updated the identities only, and so did a model that a Bridge session
  reported. The entry in memory stayed old until the Host restarted. No reader showed it: inherited
  memory reads the nesting from the rows, and a Bridge Agent does not move. The next reader would have.

No other process writes the registry of a running Host: seeding and the offline birth command need the
lock of the home, and the schema is migrated before the Host reads anything.

## Decision

- **One holder.** The Host has one `HostRegistry`, made where the Host is put together. It holds the
  entries.
- **Memory only ever comes from the database, in one place.** Every transaction on the registry goes
  through `HostRegistry.write()`, also the larger one of a birth. If it wrote anything, `write()` reads
  the entries again when it ends. No write method has a part in this, so none can forget it.
- **Also when the transaction failed.** A COMMIT that raises may still have reached the file. A birth
  that is rolled back leaves memory as it was, because the database is.
- **In the order of the commits.** One lock covers a transaction and the reading after it, so an older
  state never replaces a newer one.
- **A failed reading does not fail the write.** The row is committed, and a birth that was told
  otherwise would delete the workspace of an Agent that exists. The error is logged, and the next use
  of the registry's database reads again. Until then memory is behind.
- **Read-only.** Readers get live `Mapping` views: the entries, the workspaces, and the identities.
  A view computes its value from the entry and stores nothing. The entries are frozen.
- **The list hears it.** The registry says when what it holds has changed, and the Agent list is built
  again.

The model an Agent runs on is not the registry's: the runtime knows it. The identities read it there.

## Alternatives rejected

- **Read the row on use.** This needs no copy at all and was the first idea. But each step that leaves
  the interpreter waits for its lock again on return. Measured on a made-up registry of 1,146 Agents,
  median time, alone and beside one thread that computes without a pause:

  | Read | Alone | Beside it |
  |---|---|---|
  | one entry | 0.35 ms | 424 ms |
  | all entries, a row each | 5.1 ms | 5.4 s |
  | all entries, in one row | 3.5 ms | 380 ms |

  The thread is a harsher neighbour than the real one, the parsing of a long session record. But that
  parsing is what made the Agent list miss its deadline, by the same waits. Several of the readers run
  on the event loop, where one such wait stops every request.
- **Put what was written into memory after the commit.** Every write method would have to say what it
  wrote, and after a COMMIT that raises nobody knows what is true.
- **Read again only the Agents that were written.** It takes as long as all of them in one row, and
  needs a list of them that a write method could leave incomplete.
- **Keep the copies and update all of them at each write.** That is the rule that was broken three
  times.
