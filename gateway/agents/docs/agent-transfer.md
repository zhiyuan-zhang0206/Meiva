# Agent Cross-Machine Transfer

`POST /api/agents/{id}/transfer` moves an idle agent and its
runner-local workspace to another live agent runner. The CLI entry point is
`meiva agents transfer ID --to MACHINE --operation-key KEY --no-message`. The destination's supported harness,
effective model and reasoning effort are verified before a new transfer starts.
An active turn, an outstanding lifecycle command or an open upload batch blocks
transfer. A paused, stopped or invalid destination also blocks transfer.

## Operation identity and recovery

Both the CLI and REST API require a caller-chosen operation key. Generate a
unique key and keep it before the first request. After a timeout or lost
response, retry with the same `--operation-key` (REST `operation_key`), agent,
source, message, destination and, when scheduling, the original `--at` value.
Older REST and CLI clients that omit the wire key must be updated before
submitting to a keyed gateway. Existing appointments that invoke the updated
CLI without a key derive a stable key from their original schedule ID.

The gateway looks up the authenticated principal and operation key before
checking current placement. The recorded request digest includes the agent,
destination, source and message. Reusing the key with different inputs returns
HTTP 409. A successful response carries the `transfer_id`. The corresponding
`runtime_transfer_results` row records the request identity, original placement
revision and workspace generation, target, sealed source cut, staging digest
and outcome. A committed result remains queryable after later moves.

- **`PREPARED`** reserves the agent for this request while the two runners
  establish local receipts. Cutover and abort both take the same agent row lock.
- **`COMMITTED`** records the placement change. A retry completes the current
  target's pending work or returns the historical receipt if placement has
  advanced.
- **`ABORTED`** records a failed attempt. The abort action discards only the
  matching ticket's private target staging while the original placement and
  expected local generation still hold. A new attempt uses a new key.

A runner keeps working after the gateway stops waiting for it, so a timeout
says nothing about a step's outcome. Staging and promoting ask a second time
after a timeout: the repeat queues behind the first run on the runner's
workspace lock and answers from what it recorded. A step that is still running
after that leaves the transfer unresolved; `503` then names the state: before
the cutover, "unresolved", after it, "committed" with the placement already on
the target. In both, retrying with the same operation key is the poll that reads
the result, and the CLI says the same when its own wait (120 s) ends without
an answer.

If an RPC or database commit returns an uncertain result, the gateway consults
PostgreSQL. A confirmed commit continues forward. A `PREPARED` attempt can
transition to `ABORTED` only while the original source placement holds and no
runner action is in flight. When the primary or action state prevents a
decision, both runners retain what they have and a retry uses the same key.

## Seal, publish and wake

1. The gateway reserves the operation before contacting either runner. For an
   settled source, the prepared transfer reservation prevents new runtime
   admission. The live host joins the agent's turn and provider close before returning a
   receipt bound to its PID and home. An offline source must have neither a
   live host PID nor a live provider controller registration. Source export
   requires this drain, the reserved idle placement and an acknowledged
   atomic PTY fence at the source's `session_index`. This is the source cut
   for the current protocol. An unreachable or legacy PTY service cannot
   acknowledge the cutoff. The runner retains an immutable export under the
   transfer ID and records its digest with the cutoff. The [file and byte
   ceilings](../../../base/config/docs/workspace-transfer-limits.md) apply
   before reading the source workspace and throughout transfer.
   Before opening either full or history-only Antigravity history for export,
   the runner flushes the agent's committed input locations to their local
   companion files. A publication failure blocks export and raises the
   input-binding alert. On the target, a managed record requires a matching
   local source binding before a timeline or quote can associate a USER_INPUT
   with an inbox message.
2. Target prepare records the local workspace generation and whether an active
   workspace exists. Import pulls the framed `MEIVA_WS_V1` bundle through the
   gateway, checks its digest against the sealed source export, extracts it in
   ticket-specific staging and verifies the extracted tree against the
   manifest. The manifest also binds any machine-local External preparation
   journal by agent, epoch and file digest. For declared Codex SQLite rows, staging verifies the destination's
   primary keys and writable columns and commits the relocated writes in a
   temporary SQLite snapshot so that deferred foreign keys are checked. The
   runner holds a write reservation on the live store while taking the snapshot.
   The target also durably stages copies of indexed records from ended epochs
   before committing its staging receipt. Source export and target staging
   verify the record bytes against the committed anchor chain, including the
   decoded range of a compressed rollout. The target publishes each complete
   copy directory atomically. Reusing its copy ID requires matching content.
   The staging digest binds the raw bundle digest, transfer identity, both
   generation boundaries, source cut and relocation rules. This stage leaves
   the active workspace and provider state untouched.
3. The cutover transaction checks the original placement, idle status,
   source shell cut, matching staging digest, destination eligibility and
   blocking activity. It atomically marks the result `COMMITTED`, advances the
   placement revision, assigns the transfer ID as the destination workspace
   generation, clears runtime ownership and records the transfer audit event.
   It publishes the staged historical bindings' target machine and locators
   in the same transaction, after checking that the source bindings still
   match the copied versions.
   The database keeps runtime admission closed until the transfer's launch
   intent commits.
4. Under the target claim, promote checks the local generation and the staged
   digest. A durable local journal tracks the workspace swap and restored
   harness components. Claude Code session files stay private to the destination
   runner account, which also resumes and reads them. The restore confines each
   path to the destination project and publishes the complete file atomically
   so readers can use the existing transcript path. The runner backs up an
   existing active workspace under this ticket, verifies the replacement, and
   restores the preparation journal and carried registry and provider data,
   including Codex rollout, index and SQLite session data. Each
   declared Codex history table replaces the transferred session's rows and
   verifies the resulting row set. Deletes precede inserts because Codex's
   projection-state cleanup trigger also deletes the same session's realtime
   items. A sealed empty row set clears earlier rows for that session. A
   missing history store is recorded separately from an empty table, and
   undeclared tables carry no row set. When all carried components complete,
   the local generation becomes ready and the target records readiness in
   PostgreSQL.
5. Launch rechecks the ready local marker and current placement under its own
   claim. A single transaction records the launch intent and enqueues the
   completion prompt. The ordinary inbound signal wakes the destination. The
   destination host takes the same agent lock and verifies the current placement,
   durable launch identity and the local ready marker before acquiring ownership
   and building the runtime. A retry finds the durable launch result and avoids a duplicate wake
   intent. Once ready and launched, finalization removes the ticket's target
   backup and retires the matching source workspace and carried registry
   records. Unsupported or missing provider transcripts stay on the source and
   are included in `harnesses_not_transferred`.

   Only the current harness session moves whole. Earlier harnesses carry
   history only and keep their resume state and registry entries on the
   source. The target stores indexed, ended epochs by binding, including
   sessions that are no longer in a provider registry. It preserves the
   transcript bytes so offsets and digests used by timeline and quote stay
   valid. For earlier sessions without an indexed binding, the provider's
   history-only copy still moves.

   Any pending provider-native background work follows the [background-work
   recovery contract](../../../base/lm/harness/docs/background-work.md).

Indexed record bytes travel separately from the workspace bundle as verified,
fixed-size parts. The bundle carries the sizes and digests used to request those
parts. A failed copy leaves verified partial data on the target and a retry
resumes from the first missing or damaged part. The independent history ceiling
allows 8 GiB per file and 16 GiB per copy. The same source, cut and part digests
apply to both transfer and history repair.

## Repair historical bindings after a move

Run `meiva agents repair-history ID --from SOURCE --dry-run` to list the
indexed bindings still on a former runner and the current destination. The
preview reads the binding catalog and works while the source runner is offline.

Run `meiva agents repair-history ID --from SOURCE` while both runners' ops
services are reachable. A paused source can serve the copy. The command leaves
the workspace and runtime placement alone. It publishes all copies in one
transaction after rechecking placement and the source binding versions. A
source record that is missing or fails its anchor check leaves bindings on
the source, as does a concurrent transfer.
After success, repeating the command returns an empty list, including after
the source runner goes offline. A failed publication can leave a local copy
on the destination. Locators are published only after every required file
has been durably copied. During a transfer, target staging installs an active
Claude continuation in the destination runner's private project directory
before cutover can publish the locator. Both staged continuations and restored
Claude files require real directories owned by the destination runner.
A replay verifies the existing provider file, archive and required sidecars,
then syncs their directory chains before acknowledging stage.
Abort removes a provider file only when it shares the staged file's inode.

## Placement and local action fences

Each runner takes a process-shared local per-agent lock before acquiring a
durable action claim. The claim checks the current machine, placement revision,
ticket state and local workspace generation. It remains in PostgreSQL while
the runner works outside the database transaction. A placement change refuses
while a claim is outstanding. A retry can recover the same action under the
same local lock once the preceding writer has released it. When a target stage
claim survives a disconnect, the target checks for a durable bundle under that
claim. If the bundle still needs to arrive, the claim stays in place and the
gateway fetches the immutable export for the same ticket and digest from the
source. The target rechecks its generation before accepting the bundle.

After T1 moves A to B, T2 moves B to A and T3 moves A to B again, T1 still has a
valid historical result. A delayed T1 promote, ready, launch, abort or finalize
fails the current-placement check and cannot change T3's files, registry,
provider state or runtime ownership. An in-flight T1 action blocks a later
placement change until that action ends or is recovered.

## Schema rollout and runtime cuts

The ordinary baseline still admits compatible gateway and runner binaries.
Transfer execution requires the named `20261129T221252_runtime-transfer-fence`
forward marker and returns HTTP 503 until it is applied. The first compatibility
release carries the marker declaration and tracked SQL. Applying it later
requires an exact compatible release pin and the [explicit forward migration
procedure](../../../base/deploy/schema/docs/migrations.md#forward-migrations-during-a-mixed-version-rollout).

The current protocol binds the workspace and provider snapshot to the sealed
shell cutoff. Provider source-stream and effect cuts for online handoff depend
on the B4 binding and M6 effect receipt work.

## Scheduled lifecycle attempts

`meiva agents transfer ID --to MACHINE --at +60s --source agent:ID --operation-key KEY --no-message`
and
`meiva agents restart ID --at +10m --source agent:ID --message TEXT` submit
one system-owned `at` schedule. ISO timestamps must include a timezone. The
receipt includes `schedule_id` and `run_at`; cancel through
`meiva schedules cancel SCHEDULE_ID` before it fires.

For transfer, the appointment and its receipt commit together. Retrying the
same operation key and original `--at` string returns the original schedule ID
and timestamp, including for relative times and after placement changes.
Changing the request under that appointment key returns 409.

A new submission validates placement, configuration and destination harness/model
availability immediately. A running target is accepted for a future attempt.
Only a different caller operating on a running target sends a wrap-up notice
at submission. Self appointments and appointments for sleeping targets send
no submission message. An agent can finish its current turn while awaiting its move.

At the deadline the operation makes one attempt, requiring an idling target,
including for native restarts. A running turn receives a
refusal notice without interruption. Success uses the ordinary destination
wake/restart note and sends an agent caller a completion receipt. A failed
self appointment messages the target, waking it if needed. A peer's
failed appointment messages its agent caller; it additionally messages the
target only when that target was running at the attempt. A sleeping peer stays
asleep on an environment failure. There is no polling, inbox lock or automatic
harness rollback.

External harness transfer prechecks probe the destination runner and validate
its effective birth/overlay model and reasoning effort before stopping the
source. External restarts probe launchability even without a model or harness
overlay edit. Workspace export still enforces transfer byte and file ceilings
before packing; its runtime refusal follows the same outcome routing.


Scheduled restart uses a dedicated internal runner action. Its row-locked
quiescence guard runs before host settlement; a claim that wins during gateway
validation therefore rejects the attempt without stopping that running turn.
An accepted scheduled restart uses the ordinary restart path, including for
a same-harness restart, and queues the restart note with the wake. Failure routing re-reads status so a claim-race
refusal reaches the now-running target as well as an agent caller.
