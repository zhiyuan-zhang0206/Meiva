# Historical bindings move with their records

A provider transcript can outlive an agent's placement or the newest registry
entry for its harness. After a transfer, that transcript could be present on
the destination and the binding would still send previous-epoch timeline
reads and quotes to the source. Retiring a runner then cut off readable
history.

Use the ended epoch's committed binding as the source of the copy. Store the
original transcript bytes and companion evidence under a binding-scoped
location on the target. The workspace transfer publishes the new location
and machine with the placement change. The repair command uses the same
copy and publication rules for an agent already on its destination.

The existing provider restore rewrites paths for session resumption. Reusing
its output for indexed history would shift byte offsets and invalidate seal
digests, including coordinates repaired by re-anchoring. Retaining separate
historical bytes preserves the evidence and lets timeline and quote read
them without creating a resumable session. Keeping historical reads on the
source would retain the dependency on the runner being retired.

Review added verification at both copy boundaries. Equal-length source
edits can break timeline proof without changing the size of the file.
Comparing the committed anchor chain before export and before staging
keeps the binding on the source when proof fails. Publishing the snapshot
as one durable directory keeps a replay from replacing files already
staged for that copy ID.

## Indexed record bytes in agent transfer

An indexed epoch continues to route timeline and quote through its committed
record locators. Copying only provider resume state left earlier locators tied
to the old runner. Rewriting earlier transcripts would invalidate their raw
offsets and recorded row proofs.

The transfer stages verified original bytes before publishing the destination
locators. History and workspace data have independent size limits because a
small workspace may own several large transcripts. An export describes
aligned parts with digests. The target validates any retained prefix, resumes
from the first missing or damaged part and proves the committed cut on the
completed copy. The move preserves the indexed offsets, including already
committed reanchors and input revocations.

An active Claude session may acquire new byte offsets when the transferred
provider file rewrites its workspace paths. Its old binding closes over the
original sealed cut on the destination archive. The same placement transaction
opens the active binding in the same epoch with the new coordinates. For an
already-moved active session, the repair proves the seam against the current
file and preserves that file. A reply or pending locator that cannot be proved
prevents the cutover.

The continuation becomes durable before the placement commit so an interrupted
promotion leaves a usable locator. The target owns a temporary hard link until
promotion completes. Abort can remove an uncommitted provider file by inode
identity. The existing publication gate and candidates commit alongside the
continuation through the same mechanism as the operator split.

A successful replay repeats the ancestor directory sync. A surviving pathname
after a failed sync is insufficient to acknowledge a stage, because a later
host crash could still roll back that directory entry.
