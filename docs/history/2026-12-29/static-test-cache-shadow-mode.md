# Measure the static test cache in shadow mode

Measure the cache against the existing static pytest results before using it for
test selection. A cache hit needs an observed passing file to support a savings
estimate. A hit that fails in any shard is evidence of a key that should have
been invalidated.

The unit of reuse is a file, while the current duration-based split assigns
individual cases to shards. Combining all shard reports preserves that
difference without changing scheduling. Recording from a single shard could
turn a partial run into a file pass. Wait for the complete validated matrix
before refreshing the shared snapshot.

Test selection remains a separate decision. The shadow results provide the hit
rate, failure evidence, and unbounded-input reasons for that decision.

[CI test gate](../../../.github/test-gate.md)

The v2 protocol adds [runner evidence](test-cache-runner-receipts.md).
