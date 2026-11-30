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
placement, harness, generation, owner or entering `terminated` clears the
previous lease in the row update. Transferred agents also require a committed
launch record and a matching ready workspace generation. Admission holds the
local workspace generation lock across its PostgreSQL transaction.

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

The host settles its machine's `running` rows to `idling` at startup. The beat
terminates crash-marked idling rows past its grace using `last_turn_fatal_at`.
New host boots mint a fresh generation and lease at the next admission.

## Entry points

- `agent/ownership/hosted.py` — admission, settlement, lifecycle apply, the start-up settle
- `agent/ownership/corpse_reap.py` — crash-dead row termination; scope is the machine, idling, past the grace; the host announces what it returned (`services/agent_runner/agent_host/lifecycle/shells.py:reap_and_announce_corpses`: the change hint, then the browser pages)
- `agent/ownership/inbound.py` — the owner lock every inbound queue mutation takes
- `agent/ownership/hosted.py:apply_hosted_lifecycle` — executes the claimed restart/terminate command and marks it done in one transaction; returns what it applied (`AppliedLifecycle`)
- `agent/ownership/lifecycle_plan.py` — the pure decisions of that apply and of closing a turn (executable kind, the continuation note, the shell cutoff, what a turn close stamps and settles and whether an inbound row is owned); `agent/ownership/audit_payloads.py` — the audit payloads of an admission, a settle and a corpse reap
- `hosted.py`, `corpse_reap.py` and `inbound.py` are effect shells, marked `none` in `agent/ownership/meizel.toml` with that reason: each runs the transaction (the SQL, the audit row, the event emit, the log line) and asks `lifecycle_plan.py` or `audit_payloads.py` what to do; the directory's default is `strict`
- `services/agent_runner/agent_host/lifecycle/shells.py:apply_lifecycle_command` — apply, then the post-commit cleanup a terminate owes
- `services/agent_runner/agent_host/host_beat.py` — the host beat (liveness and the corpse reaper)
- `base/native_process/runtime_incarnation.py` — context-bound execution identity

Related: [Hosted Runtime Admission](../startup/docs/admission.md) and [Agent Lifecycle](../docs/lifecycle.md).

## Lifecycle commands

A restart or terminate command is an `inbound_messages` row that moves
`pending -> claimed -> done`. The claim node claims the oldest open command at a
turn boundary (`agent.db.claim_inbound_batch`, returned alone) and the graph
ends the turn. `apply_hosted_lifecycle` then fences on the incarnation's
generation, owner and lease, executes the command and marks it done in **one
transaction**: restart idles the row and releases its runtime identity, so the
next admission mints a new generation; terminate writes `terminated`, keeps the
generation and owner as historical identity and closes every open terminate of
the agent. Native admissions also close outstanding foreground interrupts for
the departing lease, generation and admission timestamp under the same owner
lock. A completed or terminated foreground uses `target_gone`, and a restart
or forced revocation uses `fenced`. The first actual stop remains in its
checkpoint and inbox receipt. The applied command holds the release receipt, keyed by command ID
and the original lease. After an unknown commit it restores the harness switch,
shell cutoff and ancestor notification that drive post-commit work. The
lifecycle wrapper carries the command ID across a failed receipt connection
and resolves that command before running its follow-up. A
command claimed by a host that died before applying is claimed again by the
replacement. Resurrection closes every older open command as superseded, so a
restart or terminate queued in the previous life cannot act on the next.

A restart that ends an unfinished turn also queues the note that continues it. The
caller of `apply_hosted_lifecycle` states `resume_turn` (the claim found the agent
mid-turn, not idle; see [Turn interrupts (interrupt, terminate and restart)](../graph/docs/turn-interrupts.md)), and the
restart's transaction then inserts one pending `system_note` with
`note_tag='lifecycle_restart'` and the restart's own source, so a restart is never
done without the note that wakes the agent through the pending scan. Idle agents,
terminates and the lease-control path (no graph ran) queue none.

Force terminate is not a command the host executes. The API writes
`terminated` itself in one transaction and then asks the home host to cancel the
running turn (`POST /cancel-turn`, best effort); the force's own terminate command
keeps older queued input from auto-resurrecting the agent, since an automatic
resurrect needs a trigger newer than every terminate command of the agent. The same route,
without the status write, is a native interrupt: `POST /api/agents/{id}/interrupt`.

A runtime generation is not a graph work identity: a cancelled turn leaves its
checkpoint mid-turn, and the next invocation starts halted and waits for fresh
input instead of continuing it.

Requested PTY cleanup runs after lifecycle commit. Graceful apply and force
terminate capture the next monotonic shell ID under the agent row lock.
Each cleanup attempts only listed IDs below its cutoff, excluding page sessions,
through the existing backend identity checks. It never holds the lifecycle lock
across PTY calls or chases later allocations. Errors stay visible without rolling
back termination; crash leftovers and late sessions require operator cleanup.
`apply_hosted_lifecycle` runs nothing after its commit: it returns an
`AppliedLifecycle` (kind, agent, shell cutoff) and the host executes it, because the
shell backend sits above this package. `apply_lifecycle_command` publishes the change
hint, releases the agent's browser pages and, when a terminate asked for it, cleans the
shell sessions below the cutoff. Each is attempted even when an earlier one fails or is
cancelled, and the first failure is raised after the attempts. Ordinary browser-release
errors remain best-effort warnings.
See
[the cleanup decision](../../docs/decisions/runtime/processes/2026-10-10-termination-pty-cleanup-after-commit.md).
