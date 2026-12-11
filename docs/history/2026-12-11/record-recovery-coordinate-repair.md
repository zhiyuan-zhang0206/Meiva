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

The next review found two additional coordinate readers. A repair retires
superseded byte witnesses in the same transaction as the cut. Ambiguity
requires multiple currently observed copies, since a former offset and
its repaired offset can describe one logical record.

Antigravity's local input ledger remains append-only. New bounds store a
provider row digest, which lets standalone record and quote readers
validate the target even without access to the recovery transaction.
Legacy bounds can use an unambiguous sent-request proof. The scanner also
uses the current repair's byte proof to recover the input and its time for
pickup ordering. An unproved association is withheld and emits an alert.

A later review found that a local quote could reattach a legacy key after
the scanner had rejected the same association. If an unproved old entry
had only a text signature, a replacement with the same request text
could pass the standalone reader's fallback. The revocation now lives
beside the input ledger as a monotone set. Its atomic durable write
precedes the database cut, so every reader uses the same rejection after
a successful seal. A retry of the seal does not rewrite an existing
revocation. The original input ledger bytes remain unchanged.

The next review superseded writing a revocation before the database
transaction. A rollback followed by restoration of the original provider
row otherwise left a permanent local denial. Each legacy bound entry
now has a committed current location or revocation. Each repair composes
that location with its own byte mapping and commits the result with the
cursor. Committed state is published to the reader's local companion
afterward and retried by the scanner if publication is interrupted.
Database-backed record and quote readers also load the authoritative
state while local publication is pending.

Transfer review found that a committed revocation could still be pending
on disk when the source exported the ledger. The target could then use
legacy text matching on an edited input because its transcript had a new
locator. Export now requires every input-location publication for the
agent to finish, across both current and previous harness sessions.
The target requires a matching local source binding before attaching a
key to a managed Antigravity input. This also protects reads of historical
bundles created before the publication check.

CI exercised upgrade and fresh-install configurations. The coordinate
migration follows the usage-queue expansion because it writes both timeline
and usage references. Applying that expansion and its dependent migration
in one transaction lets each intermediate schema retain a valid migration
ledger. Group convergence reinstates the same input-location and coordinate
grants as schema installation, including read-only access for the gateway
on the input-location table.

[Production follow-up: re-anchoring a rewritten Antigravity epoch floor](antigravity-epoch-floor-recovery.md).
