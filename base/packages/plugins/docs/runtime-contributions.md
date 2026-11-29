# Plugin runtime contributions

## Immutable declarations

Plugin faces return frozen PluginContributions values. Merging preserves tuple declaration order and rejects multiple config owners; each ExtensionRegistry represents one enabled plugin set, and reload builds a new registry.

`plugin.py` owns the SDK surface, `default_config.py` owns config, and `agent_runtime.py` owns hooks, state, prompt sections and compact preparation. Metrics, inspector and provider faces serve their own processes. There is no import-time global contribution ledger. The explicit model catalog travels into section builders. State fields are namespaced by plugin except the shared `messages` reducer; security findings, attachments and skill reads are SDK-owned core writes. Context notes may opt out with `None`; stable rank order puts lower ranks nearest the head, and `on_fork` is for notes whose inherited form would be wrong. SDK wraps stack in load then declaration order, with later wraps outermost. These consuming contracts are described in [plugin spec v2](../../../../docs/conventions/extensions/plugin-spec-v2.md).

## Runtime face admission

The load gate compares manifest and provided contributions in both directions, and for each plugin only on the faces that loaded in this process. A face the caller asked for but never imported contributes no keys, so a surface-only child never judges a plugin's runtime declaration. A failed declaration, manifest or state validation excludes that plugin and reports the failure without excluding other plugins. Declaring state without a supplied state gate is a caller error.

Child surface-only loads must stay off the agent runtime and LM stack; heavyweight state validation is injected only by callers that run agent code. `loaded_state_classes` reads only the runtime faces already present in this process for serializer allowlisting. A broken face reports a sink failure and contributes no classes rather than crashing serialization. No discovery or import is needed on the per-payload read.

## Runtime modes

| Load mode | Files selected before execution | Registry scope |
| --- | --- | --- |
| SDK surface | `plugin.py`, `default_config.py` | SDK namespace, wraps, skills and config |
| Native | SDK files, `agent_runtime.py` | SDK and Graph hooks, state classes, notes, and prompt sections |
| External | SDK files, `external_preparation.py` | SDK, graph-free preparation hooks, harness handoff and compact sections |

[Face loading](../loading/faces.py) and [registry assembly](../loading/registry.py) share the same selection. A Native face already present in `sys.modules` is excluded from an External registry. A plugin with runtime declarations or a Native face must ship an explicit External face before the External route admits it. A missing enabled plugin, incompatible contribution, or failed SDK installation refuses the External route with the plugin name. A missing disabled entry is reported and discarded. SDK admission reverses partially applied actions and reinstalls the previous SDK surface on a failed External refresh. SDK-only loading and Native's per-plugin failure containment retain their existing contracts. An SDK installation explicitly created in External mode retains that mode on refresh and precludes the legacy Graph state upgrade.

The static structure gate scans built-in SDK, config and External faces with the [shared preparation package](../../../../agent/preparation). It follows eager SDK and config dependencies and the declared preparation code's deferred imports. The real loader uses CPython monitoring while executing an enabled plugin's face, declaration, SDK installation or guarded callback. This includes machine-installed plugins, ordinary module and from-list imports, dynamic import calls, and execution through a file loader. Explicit Python import calls are checked in importlib before it looks up each resolved from-list member on the package, including members already in the process cache. A violation refuses the route even if plugin code catches the import error. The guard is scoped to synchronous callbacks on the calling thread. The subprocess gate exercises selection, declaration, SDK refresh and real preparation in fresh Python and after warming Native. It observes attempted imports, including cached imports and code executed from a file path. Plugins execute trusted Python code under this contract.

## Turn preparation and recovery

[Preparation contracts](../../../api_contracts/preparation.py) carry a plugin-owned JSON payload, schema version and state version. The pure hook receives a snapshot, the compaction version and explicit observations. A delta contains the base snapshot, attempt identity, optional replacement payload, optional note text and deferred effect names. Unknown schema versions stop the preparation route. Payload changes can occur without a note. State is keyed by plugin and hook. Each settlement advances its version and carries the attempt identity and original update, including effect-only or empty results. State application checks the base and accepts replay of the exact delta. Preparing the same settled attempt again fails against that snapshot. The runtime owner reads the durable receipt by attempt and hook before preparing, including receipts older than the latest snapshot, and accepts notes and effects at context settlement.

A result-bearing operation reserves a stable key from agent, epoch, attempt, plugin, hook, phase and batch. Its input digest covers the ordered candidates, effective parameters and input values. The call plan stores the canonical JSON and exposes a deeply read-only view. Object keys are canonicalized while array order matters. The stored intent also binds the schema and base versions. Reusing a call key with a different digest or version conflicts, including after a provider retry. Settlement receives the issued plan plus observations. Memory recall takes the threshold, limit and exclusions from the plan and the returned hits and local presence from observations. Skill recall takes candidate descriptions, targets and skill paths from the rank plans and scores from observations.

The Host persistence layer will claim pending intent under the owner lease using compare-and-set before dispatch, then call the provider outside that transaction. Re-entry after a committed result reads its stored result and usage references. A dispatch with an unknown outcome uses provider lookup or the original provider idempotency key when supported. Without reliable proof or replay guarantees, the Host records the hook's fallback and marks usage unknown. A late receipt can reconcile usage while the prepared content stays fixed. The Host commits the prepared route and delta against their input versions, then applies accepted state and effects exactly once. This change provides the contracts and leaves live dispatch and storage to the Host migration.

### State inventory for migration

| Owner | Existing reads and writes | Preparation and settlement |
| --- | --- | --- |
| Memory passive recall | `memory.injected_paths`, `memory.window`, `compact.version`, inbound tail, compact prediction and agent settings | Plan the actual gateway search-and-rank request with the bounded query, parameters and sorted exclusions. The gateway owns candidate retrieval for this endpoint. The settled hit and local-presence snapshot determines note text and paths. A new window clears exclusions even on an empty result. Paid dispatch stays with the existing Graph adapter until the Host can persist intent and result. |
| Panel soft limit | `meiva_to_user__panel_written`, `meiva_to_user__reminded`, `meiva_to_user__last_seen_compact`, `compact.version` | The observed word count and cadence determine the reminder. Clearing a pending write, re-arming below the limit and re-arming after compact can each settle without a note. The SDK writes through a supplied preparation-state writer when the context carries one, and through the existing Graph channel during Graph exec. Both modes can use the same bounded, graph-free panel reader. |
| Self evolution | Agent identity and workspace | The preparation declares a seed-file effect. The current Graph adapter only creates a missing file. |
| Fleet | Prompt and plugin config, no turn state | Prepare compact text and handoff through graph-free contributions. |
| Code | Native SDK cwd, injected paths and content hashes, compact bookmark | The External face declares no preparation hooks. Existing context-file injection belongs to the Native exec state slot. |
| Framework hooks | Messages and tool pairs, compact bookmark and version, `skill_reads`, `skill_recall`, `capabilities.indexed` | The skill planner shares query rendering, exclusion logic, peer gate wording and ordered rank-batch construction with Graph. It treats a failed peer gate as permission to plan ranking and failed rank batches as an empty result, preserving compaction resets. Graph owns live dispatch, repair, soft compaction, question reads, and capability drift. Initialize these values and pending reset/control/harness inputs from the sealed checkpoint before switching the live route. |

See [Graph hook ordering](../../../../agent/hooks/docs/hooks.md). Shared note shaping, attachment rendering and bounds, and synthetic context-reset and control input keys take only data. Native Graph continues to supply its message and routing adapters.

## Activation attribution

A runtime activation joins its declared contribution on the same plugin, surface and identifier, carrying the current model. Framework contributions with no plugin attribution emit nothing. record contains ordinary telemetry exceptions while BaseException cancellation continues to propagate.

The registry says what was declared; activation events say what fired. Hooks count nonempty updates, SDK wraps count control-flow changes (inner called other than once), prompt sections count nonempty prompt-build output, and compact sections count nonempty text included in a soft reminder. State writes are already covered by hooks and SDK calls have their own metering. Count every firing, not once per run: removal decisions need per-model frequency. `detail` is human-readable context, never a parsed protocol; `emit` is unguarded and production callers use `record`.
