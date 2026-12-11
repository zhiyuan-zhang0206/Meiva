# External record recovery

The hosted runner can enumerate machine-local external session bindings independently
of inbox rows and event-bus messages. A binding names an agent, harness epoch, provider
session and original process generation. Its record source owns a half-open byte
interval. Each source has its own durable cut, ordered prefix anchor, pending references
and seal receipts. The default Host constructs
the scanner and reducer and runs them through its startup and periodic wake scan.
The admitted owner runs recovery with its original incarnation.

## Admission

The Host reserves a binding ID for a new External session before provider open.
The admitted Host records the first provider session ID as soon as the original
registry generation appears, even while its record file is unavailable.
Subsequent generations can attach the same confirmed session. Another session
requires its own evidence. A launch that stopped before attachment remains
discoverable on restart. Registry read and shape errors defer only the affected
launch. A legacy import
requires a same-connection verifier for the frozen or isolated previous writer and
settlement evidence. The importer proves each source's start, last settled cut,
and handoff end against the local complete lines or checked timing version. Do not derive any of those cuts from an empty
inbox or file size. Reuse the existing registry and compatibility reader when
any necessary evidence is unavailable. Legacy imports can retain sparse settled
source keys and pending associations. Existing quote coordinates stay with
the source.

The local resolver finds the main record and, for Antigravity, its timing snapshot
and append-only input ledger. If a session-specific fork floor exists, the admitted
main interval starts at or above the verified floor. Bindings that share a record
on one machine use disjoint ranges. On a return to the same file, verify the
previous range's end anchor before assigning the new start. Gaps remain on the
legacy read route. An old recovering range can still accept evidence addressed
to entities inside its interval. Local locators belong to the authorized reader
on the owning machine and are never returned as public timeline identifiers.

## Discovery and settlement

The host's record-recovery worker scans due interested bindings in bounded
batches. It acquires an idle writer lease only for a discovered change, pending
usage settlement or an opened session. Recovery preserves the agent's idle
status and runs without a harness invocation. The inbox dispatcher wakes turns
for claimable input separately. An admitted turn recovers its record before and
after provider work. Before a resident turn, one catalog query checks whether
the live provider session and process generation still match the active binding
in the admitted epoch on this machine. If they match and no binding is awaiting
attachment or recovery, the Host skips the redundant launch lookups. It still
seals new source evidence, retries usage settlement and closes a dangling turn
under the writer fence. A cold or changed provider session follows the complete
launch path. Live flush reuses that binding check against the provider session
observed at each attempt. A retry still waits for durable settlement, with
launch recovery reserved for a changed or unproved binding. The scanner observes file metadata as a hint, and a failed
scan or a restart leaves the previous cut eligible for another scan.
JSONL recovery advances only through complete lines. A chained digest covers
the ordered prefix. Tail reads stay bounded (`BLOCK_BYTES = 256 KiB` and 256
rows per online pass), while a single complete row exceeding the regular chunk
size may still advance up to the single-row ceiling (`MAX_BLOCK_BYTES = 16 MiB`,
aligned with `RecordFile.sealed_rows` and `row_at`) and atomic timing snapshots
may read up to `MAX_SIDECAR_BYTES = 8 MiB` and drain in bounded chunks so
oversized tool outputs or long sessions do not stall recovery. Online recovery
(`HostRecordRecovery` and `OwnerRecordRecovery`) verifies the required prefix
locally in one file observation outside the write transaction (`max_prefix_bytes
= None`, streaming in 512 KiB memory chunks) before reading the bounded tail,
so appending to a large transcript never persists intermediate prefix checkpoints
across remote database commits. Callers that pass an explicit finite
`max_prefix_bytes` (such as offline activation `activate_runtime_timeline`,
which loops up to 1024 `MAX_BLOCK_BYTES` passes for a 16 GiB safety bound, or
checkpoint-resumption tests) still checkpoint and resume prefix verification
across passes under an exact revision stamp. If the file changes while a
bounded prefix check is pending, the reader verifies the required prefix again
in streaming chunks during one file observation. That fallback reads through
the required anchor once outside the owner transaction and needs a stable file
during that read, including the bounded tail read that follows. Appends between
rounds can therefore make progress without treating inode growth as proof.
Verification-only writes leave the cursor and effects untouched. A replacement
with an equivalent complete prefix can continue at the same cut. When the
prefix of an active record can no longer be proved, recovery scans in order
from the earliest unproved line. It uses committed provider identities or
unambiguous byte evidence to identify historical rows and seals new records
in file order. Each seal handles only revisions inside its cut. If the
latest verified pending timeline revision is beyond this cut, the seal
commits the eligible fresh rows and retains the pending revision for a later
batch. An older committed revision cannot replace it. Closed and inherited
ranges keep their registered byte proofs. An open Antigravity epoch whose
floor and handoff coincide can advance a rewritten floor to the first
complete boundary at or after the old offset when folding consecutive raw
rows from the old floor digest reproduces the committed cut's digest, byte
position and ordinal. The first two witnesses must occur as a pair only once
in the current file, including beyond the current batch. A repeated pair records an ambiguity
audit and holds the cut. Recovery seals the new floor and all affected live
coordinates together and starts projecting at or after the proved boundary.

A source seal prepares file reads and inbox projection before taking the owner
lock. The writable transaction opens with the current owner and epoch route in
one exchange. It locks and revalidates the binding and its selected source
cursor together. Candidate timing and duplicate proofs, publication witnesses,
and effect intents use batches so each candidate does not add a network round
trip. The seal receipt and watermark advance together with the indexed events.
A timeout before commit leaves the previous durable cursor intact. A later
scan retries from that cursor. The remaining commit acknowledgement ambiguity
is safe because replay re-reads the watermark and already sealed identities.

A repair replaces proved live record coordinates in the seal transaction.
When a pending usage, timeline or publication locator cannot be proved,
the binding retains its cut and retries. Historical body locators whose
rows cannot be verified become unavailable for display or quote until their
evidence is found again. The repair audit counts the unavailable locations.
When a digest cannot distinguish settled rows from new ones, recovery writes
one ambiguity audit per binding and saved cut. Grafana alerts for historical
locator loss or after five minutes of continuous read or seal deferral.
The deferral clock starts at the first failure observed by the running
agent host. A restart starts a new observation period. The warning is
`record_recovery_stalled` telemetry in Loki, while successful repairs and
rejected ambiguous digests are persisted audits.
See [the recovery coordinate decision](../../../../../docs/history/2026-12-11/record-recovery-coordinate-repair.md).

Antigravity timing revisions are independently discoverable and checked against the
original planner row in bounded entry and byte chunks (persisting chunk progress
in the source observation until the full snapshot converges). The input
ledger retains its original append-only observations. Readers verify a
bound entry against its provider row digest or an unambiguous sent request.
The scanner translates each legacy input's current committed coordinate
through the next repair for pickup ordering. Revocations and location
changes commit with the repair cut. The runner then publishes the
committed state beside the input ledger. Pending publication remains
eligible for retry, even when the provider file receives no new bytes.
A sent entry retains one
locator per input key and equivalent content digest until a bound or dropped
ledger entry supplies terminal evidence. The
seal records that evidence and retires the matching pending locators in one
commit. A duplicate sent entry cannot reopen an already resolved input. Only
the original parent interval supplies a bound entry to the reducer. A sidecar's
associated parent range must be proved before advancing a sidecar observation
over eligible facts. The scanner prepares a binding's primary record before its
sidecars (including verifying an existing sealed parent's prefix checkpoint when
absent) and defers sidecars while the parent record still has pending prefix
checks, tail bytes, or concurrent disk growth. Owner recovery drains bounded
prepare-and-seal passes while source cuts or prefix checkpoints advance, so
multi-chunk prefixes and sidecars converge in one recovery cycle instead of
waiting across periodic wake intervals.

The reader gathers file observations outside the write transaction. The store
also samples candidate facts, matches the bounded inbox window and projects
the record before taking the writer's owner lock. The sample carries the
ordered inbox row IDs and PostgreSQL row versions. The commit rechecks those
versions, the projected candidate set and the stream scope. A changed sample
defers the seal, leaving the source cut available to retry. After taking the
owner lock the store validates the binding revision and source cut before
passing new source facts to the supplied reducer.

The inbox window carries only the key fields used by wire-ID matching. Fetch
the full message bodies and payloads once the corresponding inbox IDs are
known. This preserves the historical matching window while keeping unrelated
message bodies off the network and off the live flush deadline.
The reducer writes any settlement facts and effect intents on the same connection
and returns the still-pending references it owns. The fact locator, pending
references, seal receipt and cut commit together. Repeating the same seal ID and
digest returns its committed receipt without repeating the reducer. A stale
incarnation or stale source proof cannot advance the cut.

## Draft and confirmed turn identity

Codex uses its provider turn and item IDs. Claude Code and Antigravity use
the original accepted input key and the binding's process generation when the
record can prove that input as the start of a turn. In the Claude Code suffix
after the verified handoff cut, an opening matched by the durable wire ID
establishes that identity before the host's `turn_opened` arrives. The seal
can index that input and carry its identity to the next cut immediately. The
host still owns both boundaries and live timestamps. Without a host
observation or enough timing anchors, recovered work blocks retain unknown
timing. Joined inputs and the legacy prefix retain their existing attribution
rules. Antigravity resolves the
input with its existing ledger outside the seal transaction. The event anchor
still hashes the unmodified provider row. For a split record batch, the seal
records the matched turn at its complete cut. Only the immediately following
cut on the same binding can continue it, while the same timeline turn remains
active. A terminal, newer turn or unmatched opening ends the continuation.
The record keeps cold projection when a live frame offers no provable turn
identity. Antigravity drafts without provider block IDs retire on the first
confirmed block of the matched turn.

## Compatibility and activation

The named forward marker admits the expanded schema. The existing Host routes
work with the marker absent. B6 defers the DDL to the explicit forward applier.
With the expansion present, the production reducer records a retryable refresh
intent for each new source cut. After commit, the Host publishes an
`AgentUpdated` hint and removes the intent after Redis accepts the publish.
Retrying after a failed publish or a failed delete can emit the same cache
invalidation again. Consumers can reconcile the source after reconnection. Existing graph settlement still owns user reply publication.

The B2 write-lease guard can be injected on the same connection. It must use the
original incarnation and hold the owner lock until commit.

The PostgreSQL recovery tests use an isolated database, the idle recovery
worker, and a recorded Codex parent return. They assert that the stable notice
and its test effect intent survive rollback and unknown commit outcomes exactly
once. Production source activation and live provider cutover require the
lease-backed External Host reducer.

## Reply attribution at admission

For an existing session's first V2 admission, the verified record end separates
the indexed historical prefix from the suffix that recovery can still read.
A completed host reply observation can establish ownership of a suffix row by
its provider block identity and completed text digest. Both sides normalize
Unicode to NFC, line endings to LF, and surrounding whitespace. The host hashes
the final full reply. A streaming block stop closes the draft's timing and
leaves publication attribution to the final reply. Sealing and later evidence
use the same resolver, which consumes an observation once. Repeated
rows with the same identity and text digest record a duplicate receipt. A live
turn waits for the completed host text, including when only streaming fragments
are available. Recovery without host observations may use a matched submitted
input key to authorize publication after that input. A conflicting host digest
persists across scans and requires a matching observation to resolve the row.

Recovery indexes visible replies whose ownership is unresolved and records each
publication candidate in the same transaction. Later evidence can register its
publication effect using the existing event's source key. The publication
worker reconciles that effect through the normal durable idempotency key.
Turn end reports unresolved rows by agent, count, and byte range. The stored
report flag deduplicates warnings while later evidence can still resolve a row.

## Recovering a record stranded by a placement change

Run the preview on the machine that now owns the idle agent, from an operator
checkout with the data-plane DSN in `MEIVA_DB_URL`. Preview is the default and
writes its proof to stdout. When the provider record was rewritten, supply the
old transcript preserved byte-for-byte outside the provider's session directory,
its verified SHA-256, and its original workspace path. The resume point is the
same unique provider row in both files. An earlier archive cut requires a
committed witness at that cut and an explicit approval for any unavailable
non-reply rows. Pending usage blocks the split until it is settled.

```sh
python -m scripts.data_plane_ops.rebind_runtime_record "$agent" --to "$machine" \
  --meiva-home "$meiva_home" --evidence "$original_record" \
  --evidence-sha256 "$original_sha256" --old-cwd "$original_workspace" > review.json
```

For a byte-identical prefix the evidence options can be omitted. For a split,
deploy the archive-capable reader before applying. After review, repeat the same
command with the same proof arguments and `--apply review.json`. If the agent
or either file has changed, get a fresh preview. After application, the idle
scanner indexes the suffix into the existing epoch. Verify that the earlier
bodies still hydrate and the final recovered reply matches the live transcript.
