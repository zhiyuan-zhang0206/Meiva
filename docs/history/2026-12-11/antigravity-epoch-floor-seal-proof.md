# Verify the saved seal when moving an Antigravity floor

An in-place rewrite can leave active witnesses for two revisions at the
same byte offset. Consecutive witness lookups can therefore accept an old
revision of a sealed range. Review reproduced this after rewriting step 12
and sealing it, then moving the floor by nine bytes while restoring the
old step and replaying an output from before the floor.

Fold the candidate raw rows into the old floor digest and require the
result to match the saved cut's digest, byte position and ordinal. The
original prefix bytes are unnecessary because the persisted floor digest
seeds the same hash chain. The unique opening pair still identifies the
candidate floor. A stale row revision leaves the saved cut intact even if
it retains an active witness at the expected offset.
