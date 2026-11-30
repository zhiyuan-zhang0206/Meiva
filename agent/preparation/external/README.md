# External before-turn preparation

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

The forward migration adds the shared preparation store. An existing schema
without the marker still starts and runs turns. It uses an atomically replaced,
machine-local journal under the harness sessions directory. Placement stays on
the owning machine to retain that old-schema journal across Host restarts. Enabling
the marker lets the PostgreSQL owner adopt a matching journal record on first use.
On the expanded schema the DB is authoritative for subsequent state changes.

A terminated External agent with no active writer can receive a normalized
`LegacyPreparationSeed` from an authorized offline read of its frozen legacy
checkpoint. The seed carries the checkpoint ID, agent, epoch, and compact
version. Supported channels include memory window and injected paths, the
user-panel write pending flag, reminder state, and the skill window, read and
offered identifiers. The import checks the current epoch and refuses to replace
an existing preparation state. Subsequent confirmations retain the source ID.
The caller owns the writable transaction and the frozen source export. This API
does not read checkpoints, activate the cutover, import private plugin schemas,
or derive provider delivery attempts from historical Graph state.

Provider SDK attachment validates its registration and loads the pinned
configuration directly from the agent metadata. Native attachment state and
the historical checkpoint reader remain separate from this path.
