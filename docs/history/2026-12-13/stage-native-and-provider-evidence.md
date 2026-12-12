# Reconcile native and provider evidence in the inactive agent database

A migrated publication reference needs its original provider binding, and
native runtime state needs the exact checkpoint rows and serialized bytes.
This slice stages both with the original placement evidence, publication
ledger, and seen state under the same per-agent writer transaction. The
reviewed source retains its table keys and row digests.

The Claude reader verifies the whole sealed span against its anchors in an
explicit staged copy. The import accepts a complete binding only when it
fits one supported transport batch and the reader's byte budget. A failed
body or an unsupported binding keeps its original keys in a durable refusal
manifest. The source manifest keeps the same bytes across retries, including
when a staged copy becomes available after an earlier refusal.

After commit, a read-only transaction reconciles the provider inventory
and the original native rows, and cold-reads the native leaves. A completed
receipt makes subsequent runs verifiers. This prevents a retry from
repairing a missing row in an already reconciled database and hiding the
difference. The output stays inactive and its receipt covers the included
staging slices.
