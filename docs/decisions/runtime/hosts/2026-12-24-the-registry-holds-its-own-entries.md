# The Agent registry holds its own entries in memory

## Context

A running Host needs the registry entry of an Agent all the time: for its label, its parent, its
workspace, its settings. The rows are in `host.db`. Beside them the Host had copies in memory, each
for its own readers: the entries, the workspaces, the identities of Agents below another one, and,
from its start on, the whole list inside its configuration. Whoever changed a row had to know every copy that showed the change, and some did not:

- An Agent that arrived by a move was missing from two of the copies. An inactive one could then not
  move on until the Host restarted.
- Nesting an Agent under another updated the identities only, and so did a model that a Bridge session
  reported. The entry in memory stayed old until the Host restarted. No reader showed it: inherited
  memory reads the nesting from the rows, and a Bridge Agent does not move. The next reader would have.

No other process writes the registry of a running Host: seeding and the offline birth command need the
lock of the home, and the schema is migrated before the Host reads anything.

## Decision

- **One holder.** The Host has one `HostRegistry`, made where the Host is put together. It reads the
  entries once at the start and holds them. The configuration of a running Host is `host.json` alone;
  that the Agents fit together and can run here is checked as they are read.
- **Memory only ever comes from the database, in one place.** Every transaction on the registry goes
  through `HostRegistry.write()`, also the larger one of a birth. If it wrote anything, `write()` reads
  and parses all entries inside the transaction, before its COMMIT, and holds them after it. No write
  method has a part in this, so none can forget it. Nothing that can fail is left to do after the
  COMMIT, so a committed write is always held; rows that cannot be parsed are not committed.
- **In the order of the commits.** One lock covers a transaction and the exchange in memory, so an
  older state never replaces a newer one.
- **A COMMIT that raises leaves the outcome open.** It may have reached the file. The thread that
  wrote reads the rows at once, and they say which. Until they are read, views fail. If that first
  reading fails too, one thread tries again each second; a write that succeeds has read them as well.
- **A view never waits.** It opens no database and takes no lock, whatever happened before: many of
  its readers run on the event loop.
- **A birth that may be committed keeps its workspace.** The new directory is removed only when the
  birth failed before its COMMIT. After that nobody knows, and an empty directory that nobody uses is
  the cheaper mistake.
- **A verified workspace is written to the row.** The start resolves the workspace of a Bridge Agent
  and refuses an unsafe one. If the recorded path leads there through a link, the row gets the
  resolved path, so no second place has to remember it and a later change of the link does not move
  the Agent.
- **Read-only.** Readers get live `Mapping` views: the entries, the workspaces, and the identities.
  A view computes its value from the entry and stores nothing. The entries are frozen.
- **The list hears it.** The registry says when what it holds has changed, and the Agent list is built
  again.

The model an Agent runs on is the runtime's, which sets it, except for a Bridge Agent: there the client
says it, the row records it, and every reader takes it from the entry.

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
- **Let each write method put into memory what it wrote.** Every one would have to say what that is.
- **Read again only the Agents that were written.** It takes as long as all of them in one row, and
  needs a list of them that a write method could leave incomplete.
- **Read the rows after the COMMIT.** This was the first version. The write is done then, but the
  reading can still fail, and memory is behind with nobody to blame. Every way out was worse than not
  getting there: old entries given out until some later write, or a reader that recovers and so makes
  the event loop wait for the disk.
- **Give out the old entries while an outcome is open, and log it.** Readers decide by them, for one
  whether an Agent is about to move away, and cannot tell that they may be old.
- **Keep the copies and update all of them at each write.** That is the rule that was broken three
  times.
