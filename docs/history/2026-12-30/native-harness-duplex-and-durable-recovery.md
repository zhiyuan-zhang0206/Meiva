# Native Meiva Harness duplex and durable recovery

The December 30 Harness audit reproduced a blocked stdout write on the event loop.
The Host could be waiting to send a newly rendered standing note while the native
process waited for the Host to drain stdout. The earlier
[standing context decision](../../decisions/agents/context/recall/2026-12-23-meiva-harness-gets-its-context-from-mmh.md)
made that exchange part of the compaction path.

An ordered stdout writer isolates pipe backpressure from command dispatch. Completed
frames queue reliably. Draft deltas can be dropped during a stall because the
checkpoint retains the completed messages. A compacted window starts with the
last standing context the process received, including the snapshot recovered
at launch from its working window. Host updates can follow asynchronously.
Waiting for a fresh snapshot would still couple progress in each direction even
with a separate writer.

The call journal and the checkpoint store answer different recovery questions.
The journal is paged in insertion order because a call can finish before the
first input or during an explicit compact operation without an input. The Host
can replay those pages whenever it starts, with the ledger deduplicating live
and recovered calls by ID. Input-key recovery alone could never cover that case.

The checkpoint store already retains the parent of each reset. Cold turn replay
reads those parents and the final window from the same SQLite snapshot. Keeping
the completing self-compact tool result in the reset write makes the boundary
recoverable without a second timeline store.

Integration verification showed that a delayed refresh could append a second
standing note after the model saw the cached snapshot. Native standing
guidance now uses one wording across compactions so identical snapshots are
recognized as already present. Substantive updates append at a claim boundary
and preserve the provider's existing message prefix.
