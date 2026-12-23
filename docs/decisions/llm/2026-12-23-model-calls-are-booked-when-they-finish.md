# A model call is booked when it finishes, not when its turn ends

## Context

The Host built the ledger rows of a Meiva Harness turn from the messages in the turn's final
checkpoint. A compacted turn then gets no row at all: compaction removes the inbound message that
marks where the turn began, so no message counts as part of it. Finding the boundary another way
is not enough: the calls before the compaction and the call that wrote the summary are not in the
final messages. An interrupted turn books nothing either, and a killed one has no final checkpoint.

`understand` and `web.fetch` run in a one-shot process whose log is discarded. Their calls, and the
decision calls of skill recall, reached no ledger after the Postgres one was retired.

## Decision

- The catalog carries a `CallRecorder`, and every chat and decision call made through it is reported
  there, priced, with a `call_id` of its own, as soon as it finishes.
- The session process writes the call to a journal file and then sends `ModelCallFinished`. The Host books
  the event at once, and books the journal again when it rereads the records of the same inputs.
  The `call_id` makes the second booking a no-op.
- A one-shot SDK operation books through the Host SDK socket, where the Host takes the Agent from the
  calling process. The Host books its own skill recall directly.
- `CommittedTurn` carries no usage. Messages are not a source for the ledger.

The operational description is in [LLM usage](../../../meiva_harness/lm/usage/README.md).

## Alternatives rejected

- **Repair the turn boundary in the final messages.** It would find the calls after the compaction only.
- **Book from the live event alone.** A Host that restarts while a session runs, or a session killed
  with events still in the pipe, would lose paid calls.
- **Book from the journal alone, at the end of the turn.** The cost of a long turn would stay invisible
  while it runs, and a killed turn would wait for the next reread.
- **Keep the journal in `meiva_harness.db`.** That adds a table to the file the record command opens
  read-only on every Host, so every existing file would have to be migrated before it could be read. A call
  would also wait behind the checkpoint being written. The two files share nothing that
  needs one transaction.
- **Let the harness write to `agent.db`.** The Host owns that file; the harness opens no Host store.
- **Price in the Host.** Both read the same archive, but the two are released separately, and the log
  line and the ledger row of one call would then come from two quotes.

## Consequences

- Each Agent on the Meiva Harness has a second small file, `model_calls.db`, next to its record.
- The ledger shows a call while the turn is still running.
- A turn that was unfinished when its Host was updated has no journal for the calls made before the update.
- A call is still lost when the provider bills it and the process dies before the call returns.
