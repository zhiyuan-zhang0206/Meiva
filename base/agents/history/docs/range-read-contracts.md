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
