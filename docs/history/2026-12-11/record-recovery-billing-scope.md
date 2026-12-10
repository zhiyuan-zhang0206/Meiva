# Keep record repair within the existing billing contract

The reply recovery change leaves Antigravity's usage interpretation on the
existing path. An initial idempotency change skipped metering added to a
previously incomplete planner step. A replayed opening and a step without an
index exposed two more settlement boundaries. Repairing the timeline can ship
independently of deciding which planner revisions produce billable calls.
[Issue #9646](https://github.com/zhiyuan-zhang0206/Meiva/issues/9646) tracks the
billing semantics. The repair regression compares the ledger against main's
ordinary append behavior with the same provider rows.

A pending reply already has a current revision. The recovery scan considers
its later physical copies and excludes previously committed revisions older
than that reference. Selecting the first matching physical occurrence let a
replay publish old text and clear the reference before the current reply.

A digest with multiple eligible interpretations keeps the existing cursor and
writes one audit entry at that cut. The stalled alert still uses the same
five-minute duration as other continuous deferrals.

The next review found a stale receipt offset and a pending revision beyond the
batch cut. See [the coordinate repair decision](record-recovery-coordinate-repair.md).
