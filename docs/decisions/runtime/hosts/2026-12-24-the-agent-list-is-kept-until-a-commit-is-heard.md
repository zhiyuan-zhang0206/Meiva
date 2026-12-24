# The Agent list is kept until a commit is heard

## Context

A Host builds its part of the Agent list from every Agent's `agent.db`. What it read of a database
was kept until the file's inode, time or size changed. After a restart the first list opened every
database, with a deadline of four seconds.

On a Host with 1,143 Agents that deadline was missed again and again after a restart, for two reasons.

- The first read of the databases takes about four seconds alone, because each waits for the disk.
  Just after the start, every Agent's lane opens the same databases too.
- Every step that leaves the interpreter waits for its lock again on return. While another thread
  parsed a long session record, the two file times per Agent and the one row per Agent of the
  registry took over four seconds together, for 0.05 s of work. Nothing had changed in those files.

## Decision

- **One signal.** A kept row is good until the Host hears a commit to its database
  (`Changes.version`). The same signal already told the list to read again. No file is asked.
- **Nothing is kept unheard.** While the Host does not hear commits, no row is kept, and a new start
  of hearing drops all rows. A database that is not installed yet is read again each time.
- **Every change is said.** `base/db/sqlite/schema.py` alone writes SQLite files. It now also reports
  an install and a migration, which change no row, and a commit whose outcome is unknown. A move
  puts a database in place without a commit, so the target Host says so itself.
- **Read before ready.** The Host hears commits, reads all databases once, eight at a time, and only
  then serves pages and starts its lanes. A database that cannot be read does not stop the start: the
  list leaves out that Agent, as before.
- **One row from the registry.** The registry's rows come as one JSON array.

The list does not see what another process writes to an `agent.db` while the Host runs. It shows that
only after the Host's own next commit to that database, or a restart. So whatever the list shows is
written by the Host, or while it is stopped. `usage_backfill` may run beside the Host: it changes only
the usage ledger, which the list does not read.

## Alternatives rejected

- **A longer deadline.** The page would wait longer, and the time would still grow with the number of
  Agents and with what other threads do.
- **Keep the file times as a second check.** They are the cost that is removed, and two rules for one
  question can disagree.
- **Only read before ready.** The list then still missed its deadline while a session of 219 MB was
  read for the first time.
- **Read during provisioning, which opens each database anyway.** Opening is 0.7 s of the 3.9 s. The
  rest is reading pages, which goes four times as fast when eight are read at a time.
- **Read session usage at the start from the last booked call.** Booking is about 3 s of CPU in the
  whole start, and without it the list missed its deadline as often.
