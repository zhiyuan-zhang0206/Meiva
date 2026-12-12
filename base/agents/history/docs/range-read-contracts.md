# History range read contracts

The checkpoint store remains authoritative for bodies. Retained compaction boundaries
are append-only: their stitched offsets do not shift. Sealed boundary rows in
`checkpoints.metadata` lazily cache `compact_segment_shape` (leading head presence,
body length, and stored non-ephemeral body message IDs derived from the boundary
checkpoint's own reconstructed messages) so single-segment locators compute stitched
offsets and match segment message IDs without replaying prior boundary delta chains.
An exact segment reader preserves its own system prompt and closing token anchor,
including delta reconstruction; an unavailable checkpoint raises instead of becoming
empty history. An existing empty checkpoint is legitimate.

Understanding nodes without timestamps remain stored but are not served.
`hierarchy.store.SCHEMA_VERSION` must increase with the corresponding migration
when the stored hierarchy columns change.
Generation cost is recorded per chunk job or grouping check and is shared by all
nodes that call produced, rather than divided among them. Node-span usage comes
from AIMessage provider usage and recorded dollar cost only. Unknown costs are
not estimates. `input` includes cache tokens. Persisted prefix usage stays
unrounded so segment boundaries cannot change accumulation; span subtraction
rounds dollars at the existing nine-decimal precision.

Exact segment reads preserve heads and anchors; immutable segment offsets and unrounded usage prefixes keep window and full-history costs identical.

Conversation history, retained boundary lists and trace lookups read the root
checkpoint namespace (`checkpoint_ns = ''`), matching the graph state readers.
Latest-checkpoint queries constrain both `thread_id` and `checkpoint_ns` so the
composite checkpoint key can serve their ordering without a per-thread sort.

## Confirmed body batches

A batch reads already-authorized confirmed event locators. Gateway probes the
target runner for its supported record-body wire versions before sending any
locators. A peer without a compatible version uses the existing window reader.
The runner accepts a batch through its Gateway-class credential and refuses
idempotent result storage. Record and inbox reads do not settle activity.

Record batches verify the binding revision, placement, epoch, fork floor and
B4 start/end anchors using short read-only transactions. Between those checks
they decode a single bounded row interval and project with the cold reader.
Plain and compressed rolls use logical JSONL byte offsets. The read budget
includes the preceding boundary byte for a nonzero plain-file floor and decoding
to the sealed end for compressed rolls. Antigravity reconciles pending inputs
against the verified interval. A corrupt input ledger makes its input bodies
pending while verified replies remain readable. Timing is included when its
sidecar matches the current record version exactly. Missing or changed source
proof preserves the sequence and source key with an unavailable body state.
Oversized proof intervals report budget exhaustion. An archived binding requires
its corresponding local session record to remain resolvable.

Native batches read the named root checkpoint in a read-only snapshot after a
caller-supplied manifest check proves epoch membership and the sealed extent.
A compact boundary's legacy shape cache is independent of this read.

## Staged provider history

A staged external history import preserves the source binding UUID, agent and
session identity, epoch, binding and placement revisions, and original sealed
range. The SQLite range owns its ordered proof parts. Adjacent parts share a
byte boundary and anchor, including spans without event locators. A single row
with more than 128 event locators can occupy consecutive parts with the same
seal. Event sequences and source keys remain unique across the binding.

`staged_record_binding_batches` takes the staged JSONL path and locators in
`(start, seq)` order. It scans the sealed interval in logical-byte order, checks
the final anchor against the source cut, and checks located blocks with the
provider's cold reader. A compressed Codex rollout keeps its decompressed
coordinates. Codex checks the rollout's thread header and declared thread IDs,
Claude checks declared main-session IDs, and Antigravity uses the conversation
path or the archived binding path because its JSONL rows lack a session ID.
The staging manifest binds the supplied path and any sidecars to the frozen
source. Where the source locator represents a Meiva inbox item, supply the
frozen sent-input projection to the body parser. Antigravity accepts frozen
input-binding locations as well as the provider input ledger. Its timing
sidecar identifies the original file inode. Preserve the sidecar as evidence
and account for unavailable native timing after a copy to another inode.

A scan uses bounded record slabs, up to 128 locators at a time, and a bounded
preceding context window. The full interval can exceed 16 MiB. A single row
larger than the byte budget, an invalid line, a moved boundary, an unavailable
body, or an incoherent anchor rejects the import. The caller passes the stream
through `import_record_bindings` in one open write transaction. Exhausting
that stream is part of verification, and the savepoint rolls back every part
if a late check fails. Retrying with a different range or parts conflicts.

Cold reads use `read_record_binding_range` and exhaust
`iter_record_binding_batches` to compare the staged range and all its locators.
`read_record_binding` still reads a single part with locators. The schema
installer upgrades legacy Claude rows in one savepoint, and the read API also
accepts the legacy layout on a read-only connection.
