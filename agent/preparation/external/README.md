# External before-turn preparation

An attempt with no planned calls writes its planned hooks and prepared
deltas together. It never needs a committed dispatch receipt before
preparing the deltas. Attempts with calls still commit the plan before
contacting any external service. Their result and replay boundaries stay
separate from the underlying provider input authorization.


The External runtime provides the stable provider input key and the inbound
facts for its batch. The enabled External face registry selects plugin hooks.
Each hook observes turn facts, plans calls against its versioned state, and
produces a delta. The runtime folds resulting notes into the input. It confirms
only after the provider establishes that the input entered the context.

The preparation store verifies the current runtime write lease under the agent
row lock. It commits the attempt, the base versions and the fixed call plans
before dispatch. The claim to dispatch a call commits before external I/O. If a
takeover sees an unconfirmed dispatch and cannot retrieve its provider result,
the same call receives its fallback and unknown-usage receipt. The runtime
reuses persisted results and prepared notes after a loss of the caller's
receipt. In-context acknowledgment applies the delta no more than once. On the
expanded schema the acknowledgment and delta can share their transaction.

The built-in hooks cover passive memory recall, skill ranking and its peer gate,
the user-panel reminder, and creation of the self-evolution lesson file. Skill
ranking uses a fixed set of parallel batches. A gate that explicitly declines
work skips ranking, while an unknown gate result preserves the fail-open policy.
Incomplete ranks leave the existing window state alone except for an explicit
compaction reset. Memory search uses the gateway's normal usage ledger. Decision
calls include the stable hook key as the usage source. The current dispatchers
execute the built-in decision and memory call plans. Workspace effects commit
their intent in the prepared record before execution and must be idempotent.

The panel observation uses the document content and modification time. Writing
the same content updates the observation and a linked-resource change leaves
the panel observation alone.

## Schema and historical import

The forward migration adds the shared preparation store. Before it applies,
the same agent/epoch records live in an atomically replaced local journal under
`harness/sessions/preparation-v1`. A transfer carries and verifies the sealed
journal, including the current state and unconfirmed provider-call receipts.
The runtime snapshots the relevant journal records before taking the owner
lock. The transaction checks the admitted epoch and uses the snapshot for
fallback when a PostgreSQL record is absent. Before using fallback, it
compares the sampled file stamp with the current one. This makes competing
offline imports conflict when the first one has changed the journal.
The runtime serializes snapshots with pre-expansion writes for the same agent.
PostgreSQL remains authoritative
on the expanded schema, including when confirming the input and its preparation
in one transaction.

A confirmation on the expanded schema shares the inbox transaction. It writes
the applied hook versions and replaces the temporary preparation with a receipt
containing the original call keys, input and result digests, outcomes and
usage uncertainty. On the pre-expansion layout each journal file has its own
atomic replacement. A later SQL rollback leaves completed file confirmations
committed. Re-entry checks the same call key and the last applied hook receipt,
so it can finish the inbox acknowledgment without repeating a provider call or
applying a hook delta again.

The first direct provider foreground requires an activation receipt for the
current agent and epoch. New births carry a versioned birth record. A return to
a previously activated provider session (same harness and matching non-null
session ID) seeds its preparation state from that epoch. Once an agent has any
previously activated External preparation epoch, switching to another harness or
starting a new or unrecorded provider session activates with a fresh empty
preparation state citing that prior activated epoch. Without a prior activated
External epoch, a lifecycle switch to a first provider records an empty context
when the epoch chain goes back to birth and the local registry confirms that the
target session is absent. Native memory and skill bookkeeping remains in the
Native context. A historical agent without a source proof remains available for
lifecycle control and its provider foreground waits for a frozen import.

A normalized `LegacyPreparationSeed` names the agent, epoch, checkpoint,
compact version and the supported memory, panel and skill channels. It also
records whether the frozen parent history contains an assistant reply.
An export can use a null checkpoint ID for a checked-empty agent. Private or
unknown plugin state requires review before a normalized seed is supplied.
Run the offline importer against the selected database on the current runner.
Its export mode samples an idle agent with no write lease in a read-only
transaction. Review the proposed seed before applying it.

```sh
umask 077
python -m scripts.host_ops.import_external_preparation --export-agent 123 --home "$MEIVA_HOME" > seed.json
python -m scripts.host_ops.import_external_preparation seed.json --home "$MEIVA_HOME"
```

The command reads `MEIVA_DB_URL` from the environment. It normalizes the
supported channels from the exact frozen checkpoint and compares them with the
seed. Before committing the receipt it takes the owner lock and rechecks the
idle writer fence, placement, harness, epoch and checkpoint ID. It rejects an
empty seed when the provider
epoch or registry still names a session. A checkpoint from another epoch or a
checkpoint with unresolved synthetic prompts needs recovery in a compatible
runtime. Import works on both layouts and records the
source, versioned state and original unresolved inbox attempt identities in the
current epoch. After a verified import the next admitted wake can use the seed.
Assistant replies observed by the foreground are persisted separately from
reasoning and tool activity in that epoch's preparation state.

For an idle agent halted with `preparation_import_required` that still carries
a write lease, run both commands on its current runner with
`--repair-halted-on MACHINE`. This mode requires the SQL store, a readable
checkpoint, the durable halt and no provider registration. The command verifies
the local agent host and its PID file before using its home for that check. The importer
rechecks the observed halt and lease under the owner lock. It installs the
receipt and clears the halt in one transaction while keeping the lease and
pending work.

A transfer clears the source write lease at placement cutover. Before publishing
the destination wake, the target uses the installed journal or a current
activation proof when available. For a legacy epoch with a readable frozen
checkpoint, the destination installs the same verified receipt as the offline
importer. If the checkpoint is missing or requires review, complete the verified import
on the current runner and retry the transfer with its original operation key.
Absence of a checkpoint at the destination does not prove that the source
provider history was empty.

The importer archives six historical plugin-private channels in the activation
receipt. The code plugin's injected hashes, paths and compaction bookmark
record which context files were surfaced. The retired SDK reminder's set
records which hints had already fired. The retired memory write check stores
paths of pending checks. Only empty memory queues qualify. The retained
checkpoint and provider transcript still own the original history.

Provider SDK attachment validates its registration and loads the pinned
configuration directly from the agent metadata. Native attachment state and
the historical checkpoint reader remain separate from this path.
