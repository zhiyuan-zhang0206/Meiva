# Memory-Indexer — interval, backoff and pruning rationale

## Interval and backoff

The 900 s interval, the fixed 60 s retry backoff and
`retry_limit=3` rest on the shared pool's write pattern (file changes arrive
through the day, many of them in batch consolidations, and a full content-hash
sweep is cheap), so a minute-scale interval bounds staleness without
measurable cost. The limit stops a
quota outage from spinning; the paths stay pending and visible in health.

These are code-level defaults in `MemoryIndexerConfig`, deliberately not an
environment knob: what counts as index content is a policy shipped with the
code, not an operational dial.

## Pruning rows outside the watched root

Rows whose path lies outside the watched root are pruned on the next pass: the
index is keyed by absolute path, and rows from an older authoring checkout would
otherwise still exist on disk and show every note twice in search.

## Generated navigation files

`MEMORY.md` and each directory's `index.md` are excluded by exact basename
(`excluded_basenames`, another code-level default in `MemoryIndexerConfig`):
consolidation regenerates them often and
they only list notes the index already holds. Rows they already have are pruned
by the next patrol.

## A vanished root fails the pass

A scan that finds no file while the index still holds paths fails the pass
instead of treating every row as deleted: the pass prunes nothing, the paths stay
pending and `/healthz` shows the failure. A root that disappears at runtime (for
example a home-directory migration moving the checkout) must never empty the
index; a genuinely empty pool has an empty index too, so it never trips this
guard.
