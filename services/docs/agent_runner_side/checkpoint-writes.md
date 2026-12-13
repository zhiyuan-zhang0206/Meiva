# Hosted checkpoint write integrity

`agent/runtime/native/checkpoint.py:PooledPostgresSaver`
owns the hosted checkpoint persistence boundary. Each `aput`, `aput_writes`, and
`adelete_thread` borrows one exclusive pool connection and enters a PostgreSQL transaction.

The hosted graph carries the original admission in its in-memory checkpoint
configuration, including in deferred saver tasks. The saver locks
`agents_meta` with `FOR UPDATE` before locking a parent or writing checkpoint
rows. With a lease, it checks the host, generation, lease and current route on
the same connection. Another admission, placement or route change rejects the
stale operation before any checkpoint, blob or pending-write row is written.

Before the [write-lease forward migration](../../../agent/ownership/README.md)
is applied, admissions retain the legacy generation and owner check. A leased
thread requires the original admission even if the caller uses an unbound
saver. Non-agent threads use the ordinary saver path. Fork checkpoint copies
are written by the birth transaction through its separate checkpoint-copy
entry point. A terminated thread can be removed through the delete entry point.

Within the same transaction, a config naming a parent must find that exact
`(thread_id, checkpoint_ns, checkpoint_id)` row. The `FOR KEY SHARE` lock remains
held until the child transaction commits. A first checkpoint without a parent is
legal; another namespace's or thread's row does not satisfy the check.

The connection-bound upstream `AsyncPostgresSaver` still owns serialization,
blob/checkpoint inserts, pipeline synchronization and cursor cleanup. The outer
transaction commits them together or rolls them back on error or cancellation.
A missing parent raises `MissingCheckpointParentError` before any child blobs
are written. The guard does not pick the latest checkpoint, reconnect a branch
or convert the parent to an empty value.

The production N-step wrapper runs outside this boundary. It corrects a
coalesced save's parent to the last persisted config and isolates buffered
saves by original admission. The final flush uses the admission that produced
the buffered checkpoint. Coalesced callbacks check authority before accepting
the in-memory change. Delta-bearing threads retire that throttle and
preserve every exact parent. Their cold reads still replay stored writes using the existing reader.

The pinned graph runtime can attempt a successor save after a previous save
fails or is cancelled. The guard rejects a successor whose parent never
persisted; Python exception context retains the original save error or
cancellation. The existing loud-failure wrapper reports the failed write.

This is a check-and-commit guarantee, not a foreign key or a guard against every
later retention operation. The row lock blocks deletion during this transaction;
it cannot prevent a later explicitly authorized deletion.
No historical branch is rewritten or repaired by a failed save.

## Hosted Native invocation

A Native graph emits evidence for each reserved chat as a row ID and the
database-assigned `claimed_at` for that attempt. The claim records the
invocation's lease in the reserved row. A completed graph step carries
`consume` for a chat incorporated into context, `defer` for an exact attempt
returned to pending by the compact checkpoint, or `unknown` for a reservation without
delivery evidence. An unknown attempt remains claimed for inspection. The
reservation excludes it from External wake and reconciliation after a harness
switch. The standalone graph uses its own claim and settlement path.

The Host saver commits a settlement checkpoint, its staged step writes, and
its applicable attempt verdicts in a single PostgreSQL transaction under the
original owner lock. Compaction deferrals settle at the compact checkpoint so the
next claim can reserve a new attempt. The final checkpoint settles the remaining
attempts. A settlement step includes a messages delta, even when empty, so
LangGraph joins that step's write task before the saver needs the staged writes.
Hosted Native advances synchronously after the checkpoint commits. A retry of
the same checkpoint ID and seal reuses the durable
receipt. A rollback leaves earlier checkpoints and their original verdict
evidence intact. Cold reconstruction only reconciles attempts bearing a
retired lease and uses their exact attempt identities. Attempts that predate the
lease marker remain untouched because their custody cannot be established.

Ordinary latest reads and Native fork selection use committed root checkpoints.
A committed intermediate checkpoint can contain an unresolved tool call. The
birth transaction copies the selected checkpoint and the writes of its
ancestors, and the child's repair hook supplies the missing `[interrupted]`
result. Writes anchored on the selected checkpoint describe work *after* the
cut and stay with the parent. The copied history carries no authority to settle
the parent's inbounds.

## Owner SQLite checkpoint transactions

`SQLiteNativeSaver` operates on the same checkpoint, blob, and pending-write
tables as the frozen native importer. It takes read and write transactions
from the owner and checks the original writer before each durable mutation in
the write transaction. Bind it to one checkpoint thread and carry the original
invocation token in the graph configuration. The owner callback checks the
current placement and claim against that original admission; the saver checks
thread scope and token equality. Use the platform SQLite transaction factory.

Run the graph with synchronous checkpoint durability so the named checkpoint
exists when the runtime writes pending tasks against it. The hosted graph
starts with control inputs and obtains messages from its claim node. A fresh
invocation that supplies a DeltaChannel as top-level input can instead submit
writes under a synthetic ID before the first checkpoint; the SQLite adapter
rejects that missing anchor. Ordinary task writes can be recovered from their original checkpoint after a process exits. Pending
writes for Native settlement stage until the corresponding new checkpoint can
commit them with receipt and projection work supplied through the settlement
port. A failed settlement rolls back all writes in that transaction. A replay of
an identical checkpoint reuses the completed transaction; a conflicting ID or
channel version fails. Delta reads use the same typed codecs and parent walk as
the importer.

`OwnerNativeTurn.admit` binds this saver to an existing `OwnerTurnExecutor`
claim and exposes it through the Native graph's inbox port. Admission checks
the local signed placement and generation, then records one Native runtime
incarnation and write lease for the original inbox receipt. Each checkpoint
write checks that admission and the exact accepted inbox fact and running
receipt. The final checkpoint must seal that chat with a consume verdict.
Settlement writes the
completion and any reply publication reference on the same connection as the
checkpoint and its staged writes. A cold reader resolves the referenced
checkpoint using the Native history decoder. Opening a new turn after a restart
reads committed state, and an interrupted claim with uncertain effects remains
pending reconciliation.

This binding covers one plain text chat with naive reply delivery. The
composition root supplies the original numeric LangGraph thread and explicitly
selects cooperative cancellation for its Native turns. A frozen owner can
drain its admitted session under the same generation.

The owner cancel route writes its existing request for the exact inbox cursor
and placement generation. The existing Native watcher claims that request against
the admitted lease. The SQLite checkpoint transaction records observed stops
and atomically settles a final checkpoint with the owner result and any reply.
When the graph finishes before a requested stop takes effect, final settlement
records `target_gone`. The existing stall guard can record a hard-unwind receipt
without a final checkpoint. Recovery keeps a previously running claim without
final settlement pending reconciliation and blocks later turns on that agent.
An admitted Native claim requires checkpoint reconciliation before later work
can run. Deferrals and SDK delivery require their own settlement support.

`TurnCheckpoints` supplies a saver and an optional read scope to the same
Native session that drives the Hosted graph. The Hosted PostgreSQL factory
opens its retained reconstruction scope and keeps its buffered flush. An
explicit SQLite binding reads the durable checkpoint through its saver on
the next session open. The integration fixture uses that Native session to
invoke the claim node, seal the final checkpoint and read a second turn
after reopening the database.

Hosted Native stop fencing, polling and terminal stop settlement use the
operations pool through `hosted_native_stops`. The Hosted turn driver also
uses PostgreSQL for abort settlement and timeline boundaries. The standalone
owner selects the Native graph for a configured and admitted
[Native prefix profile](../../agent_runner/agent_host/lifecycle/docs/owner-local.md).

LangGraph can submit the root START pending writes before its asynchronous
input checkpoint writer reaches SQLite, including during synchronous graph
durability. The admitted SQLite saver retains an early START batch scoped to
its exact thread, namespace and input checkpoint. It writes that batch in the
transaction that creates the matching input checkpoint. Other writes still
require a persisted checkpoint. A missing or conflicting checkpoint cannot
produce an orphan pending-write row.

## Frozen PostgreSQL absence evidence

The historical PostgreSQL saver joins a checkpoint's channel versions to the
blob rows it actually has. A version with no row can therefore be absent in
the original reconstructed state. The standard SQLite reader requires the
blob except for its existing inline and delta cases.

`read_frozen_native_checkpoint` reads a historical checkpoint with a pinned
source receipt and the corresponding separate omission proof. The operator
authenticates the expected receipt from the frozen migration manifest before
passage to the reader. The reader checks the snapshot and thread, both
digests, and each distinct omission in read-only SQLite transactions. It
applies an omission to the same thread, namespace, channel and version.
A proved omission that now has a stored value invalidates the proof. The
ordinary reader and live writer still use the strict checkpoint path. The
proof leaves the three frozen row sets and their import receipts intact.

The read path can be used to compare a historical checkpoint to its
PostgreSQL source. A missing parent, unrecognized codec, malformed stored
blob or unproven missing version still fails. Live admission requires its
own authority and pending-work reconciliation.

For live continuation, retain the raw frozen checkpoint tables and their
proof. The offline conversion can materialize each verified absent key as
the existing typed `empty` value in a separate writable copy. Verify the
strict reader's resulting checkpoint tuple against the original PostgreSQL
reader before publishing the derived data. Pin the source table inventory,
absence-key digest, and exact idle checkpoint ID and head digest in the
reviewed migration receipt. The head digest covers all decoded checkpoint
state, metadata and ancestry coordinates, including reconstructed messages.

Choose the actual quiesced source head. A newer row, missing ancestry, an
active turn, pending writes, or an executable graph frontier prevents the
first online turn. Settle uncertain effects at source before marking a cut
runnable. A historical checkpoint that reads successfully is insufficient
evidence of a safe live continuation.
