# Agent Runtime Ownership

`agents_meta` carries the host boot (`runtime_owner`), the ownership generation
and the write lease (`write_lease_id`). A grant in the same host boot can keep
the ownership generation and still mints a new write lease. Each queued saver,
inbox, lifecycle or audit operation carries the admission it started under.

## Admission and writes

`admit_hosted_runtime()` locks the owner, checks placement and the recovery
breaker, and records the admission attempt ID and complete runtime token in the
same transaction. An unknown commit is resolved against that record on a fresh
connection. Replaying the same attempt returns its original token, even if a
subsequent grant has already superseded it. The Host retains an unresolved
attempt across wakes until it reads the committed result or gets a definitive
refusal.
Returning the foreground slot sets the row to `idling`. When the same external
session is resident and the route still matches, it can borrow the slot again
using its existing lease. A fresh grant always generates a new UUID. Changing
placement, harness, generation, or owner clears the
previous lease in the row update. Transferred agents also require a committed
launch record and a matching ready workspace generation. Admission holds the
local workspace generation lock across its PostgreSQL transaction.

When the host first admits a turn for a seat with no active V2 timeline, that
transaction also activates its stream. External recovery reserves a first
provider session or binds the current session at its verified complete record
boundary. The host scans the record before the transaction, then checks the
file and its tail immediately before commit. Three attempts allow an initial
read and two retries for late appends while bounding admission time if the
provider keeps writing. Exhausting the attempts leaves the stream inactive
and admits the turn through its existing delivery path.

For a resident external runtime with no unresolved admission attempt, the
host first tries the normal admission transaction without sampling files. It
skips the sample only when this transaction retains the exact write lease
and confirms an active stream for that lease's epoch. Otherwise it rolls
back and runs record preflight with the same attempt ID. Record activation,
lease minting, and receipt recovery still use the existing paths.

The host records the keys it submits before writing to an external provider.
A binding created from legacy history suppresses publication until its record
contains one of those input keys. Earlier rows remain indexed and contribute
to the history count. The first matched input position is committed with the
record seal, so later recovery batches and restarted owners use the same
publication boundary. Native admission records the current checkpoint, so its existing
replies remain history when the next checkpoint is indexed.

The [transaction fence](../../base/agents/incarnation/write_lease.py) takes the
owner row before the active epoch and session binding. Each operation uses that
connection for its write. Acquire checkpoint and pending-write locks before
inbox/control locks, then append the audit rows. Sample source extents and join
a retiring session outside the transaction. The immediate harness switch
rechecks the sampled owner and route before changing the epoch. The host binds
provider reports to the bridge's original token and wakes the inbox after commit.
Reports from a revoked lease remain local, including after a same-boot regrant.

The [forward migration](../../base/deploy/schema/docs/migrations.md#forward-migrations-during-a-mixed-version-rollout)
adds the nullable lease, activation version and revocation trigger. Existing admissions retain the
legacy generation/owner contract until the first new grant after apply. Fresh
databases carry the marker in the baseline. The compatibility release registers
the marker with an unpinned release SHA, so production apply requires the
documented follow-up pin and fleet checks.

The host settles its machine's `running` rows to `idling` at startup. A fatal
turn settles to `idling` and retains `last_turn_fatal_at` until a successful
model turn. The next admission is fenced by machine, placement and runtime
generation.

## Entry points

- `hosted.py` owns admission, settlement, restart apply and startup settlement.
- `inbound.py` takes the owner lock before an inbound queue mutation.
- `hosted_receipts.py` recovers the result of an uncertain commit.
- `transfer_admission.py` checks the transfer reservation and local placement.
- `services/agent_runner/agent_host/host_beat.py` checks control database health.

## Restart and release

A restart command moves from `pending` to `claimed` to `done`. The runtime claims
it at a turn boundary. Under the incarnation lock, the same transaction settles
control receipts, applies the configuration and any harness switch, records the
release of the old generation and commits the command. A turn that needs to
resume gets a continuation note in that transaction. The next admission mints
a new generation.

The operator's `meiva agents release` drains the runtime and its resources while
preserving the identity and transcript. Release settles the current inbox,
clears the recovery halt and cancels unfinished schedules owned by the agent.
