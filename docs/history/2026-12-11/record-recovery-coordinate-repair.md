# Commit recovered coordinates with the record cut

Moving the cut alone left a sealed pending usage receipt pointed at a
previous byte offset. In a review fixture, growth before the opening moved
it from byte 78 to byte 120. The receipt then produced zero usage entries
instead of the two entries recorded by ordinary append.

Proved old-to-current row locations are applied in the seal transaction.
The writer narrows mutable receipt evidence to pending receipts for the
same seal. Queued usage reads the locked, current copy of its work before
settlement. Completed receipt coordinates and seal history remain evidence
of the original observation. Live references with no proved replacement
defer the whole seal and use the existing stalled alert. Historical body
references can remain in the index when their bytes are lost, with their
positions disabled for display, quote and publication. The successful
repair audit gives operators the number of unavailable locations.

Pending timeline revisions share the cut's batch limit. Looking at a later
copy can identify a revision still waiting on the cut. Promoting it before
the cut reaches it stalls the intervening records. The seal instead commits
each bounded batch and retains the pending reference until it can read and
verify the replacement inside an admitted cut.
