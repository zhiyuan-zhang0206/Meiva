# Recover live record tails after a prefix rewrite

An Antigravity session rewrote a previously committed transcript row in place.
A Claude Code transcript on Ubuntu lost bytes and a newline after a crash.
In both cases the prefix proof held recovery at its last committed cut while
the provider continued to write. The timeline could no longer surface new work.

Use committed row evidence to recover an active range. A surviving row
establishes a complete line boundary even when its physical offset or ordinal
changes. Provider row IDs let the writer suppress already committed identities.
For existing bindings the exact digest of a surviving row can establish the
same evidence and bootstrap its provider ID. Antigravity can reuse a step
index for a late background result, so the row kind and creation time
identify the occurrence. This lets the fleet recover
existing bindings on an ordinary scan.

Keep admission, epoch floors, frozen switches and sealed ranges proof-based.
Guessing by old byte offset, line count, or current EOF can either replay old
effects or skip the first new rows. Rebuilding the indexed prefix would also
invalidate existing timeline references. Recovery keeps those references and
records the repair in the same transaction as the new cut. A historical locator can still fail its original evidence
check if the provider changed or moved the source row.

A binding with no surviving committed evidence remains eligible for retry.
The runner reports sustained deferrals after five minutes, about ten scans
at the default cadence. Grafana owns the resulting cluster alert.

The independent review superseded the anchor selection in
[sequential record recovery](record-transfer/record-recovery-sequential-review.md).
