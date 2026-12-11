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
