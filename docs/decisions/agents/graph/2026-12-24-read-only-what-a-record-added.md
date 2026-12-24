# The Host reads only what a session record added

## Context

The Host settles the turns of Claude Code, Codex and Antigravity from the record the CLI writes. It
read that record whole at the start and at the end of every turn. A session of 200 MB took several
seconds of parsing each time, in a worker thread. That thread holds the interpreter lock, so the
event loop waited too: every web request of the Host stalled for up to half a second at each turn.

The records of Claude Code and Codex only grow at their end. The usage reader already used that.

## Decision

The Host keeps, for each session, what the rows read so far say about its turns, and reads on from
the end of the last complete row (`provider/record_reading.py`).

- **One way to read.** A read of the whole record is the same code, started at the first row with
  nothing known. It goes in pieces, because one call over all bytes would hold the interpreter.
- **In doubt, from the start.** The reading is dropped when the path or the file is another one, when
  the file shrank, when it changed without growing, or when the 64 KB before the last position
  differ. It is also dropped when an input that became known later could change a row already read,
  and after any error.
- **Marks, not rows.** Kept are the turns, their inputs, where each begins and ends, and the ids the
  projector remembers. The text of a turn is read again from its place in the file when the turn is
  committed.
- **In memory only.** Up to 64 sessions for each CLI, the last used ones. Another session, or a
  restarted Host, costs one read from the start.

## Alternatives rejected

- **Parse in another process.** The event loop would be free, but each turn would still parse the
  whole record, and the result would have to be sent back.
- **Store the position in the database.** A restart would then not read the record again. It needs a
  schema change and a stored form of the parser's state, which every change to a parser would break.
- **Keep the rows.** It is simpler than reading a span again, but a long session holds hundreds of
  megabytes.
- **Hash everything before the position.** It would find every change, and its cost grows with the
  session again.
- **Pause between two pieces.** Pieces alone keep the slowest web request near 30 ms. A pause saved at
  most half of that and made the first read three to eleven times longer.

## Consequences

- The time of a read depends on what the turn added, plus the check of the last 1,024 turns that the
  ledger keeps.
- A change that keeps the length of the file's rows, lies more than 64 KB before the last position and
  comes together with new rows is not seen. A row that is removed, added or changed in length moves
  what follows, so it is.
- Codex checks the rows of each completed turn. That check now reads the turn's rows a second time,
  once for each turn, so the first read of a Codex record takes longer than before.
- Antigravity records are still read whole. An input there is bound to its row by a journal written
  later, so rows already read can change their meaning.
