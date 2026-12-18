# The native Meiva loop as its own process (`meiva_harness`)

Status: inventory checked against `origin/main` 095991049e (2026-12-18). Nothing is implemented
yet. The design is [the target process topology](../../docs/decisions/runtime/2026-12-18-target-process-topology.md)
(§2, §3 E5, §4.2, §4.4, §5); the delivery and stop model is
[external harness CLIs own their truth](../../docs/decisions/2026-12-18-external-cli-owns-its-truth.md)
and [a restart interrupts after a grace](../../docs/decisions/runtime/processes/2026-10-20-restart-interrupts-after-a-grace-and-resumes-by-a-note.md).

## What is fixed

- `meiva_harness` starts on the first deliverable input, runs until its stdin queue is drained,
  checkpoints and exits. There is no idle timer. Its cold-start p50 is measured and reported.
- It owns `state/agents/<uuid>/meiva_harness.db` (checkpoints, blobs, writes, consumed input
  uuids). The host only reads it, read-only. The harness never opens `host.db` or `agent.db`.
- E5 is stdio: Agent Runtime Protocol input frames carrying the inbox uuid in, output frames out.
- Input shaping (quotes, upload notes) happens on the host before delivery.
- Mid-turn `claim_inbox` is deleted: the harness merges queued stdin inputs at its next model step.
- The redelivery record check reads `consumed_inputs(input_uuid, …)` in `meiva_harness.db`.
- Native admission, the claims journal and the stop journal are deleted.
- `execute_code` keeps the `ExecProcess` adapter, run inside the harness process. The SDK
  registration is per harness process, made at spawn.
- Settings and credentials come from a closed launch spec file the host writes. No `.env`.
- The checkpoint move is a two-phase host boot step: copy every agent and compare row counts,
  failing the boot and deleting the new files on any error; only then drop the old tables.

## One MMH input composer

After the system-note change lands, move inbox and context rendering into one MMH
composer. It will produce human messages and system notes for every harness, both
with the user role. MH will consume the same composed input as the other harnesses.

Today MH builds MMH context in
[`context_notes.py`](../../agent/preparation/prompt/context_notes.py), which has two
`is not Harness.MEIVA` checks and imports `NoteTag` through
[`agent.messages`](../../agent/messages/__init__.py). External harness assembly
runs separately in `HostHarnessAdapter._prepare_input` in
[`host_harness.py`](../../services/agent_runner/agent_host/invocation/external/host_harness.py).

## Inventory: what the in-process loop gets from the host today

Every row was read in code. "Design" is the target topology §5.1 table; rows marked **new** are
not in it.

| # | Today (file:line) | Target | Notes |
|---|---|---|---|
| 1 | `HostNativeTurn.admit` / `_require_admission` (`invocation/host_native.py:79-127`): generation and frozen check, `require_running_claim`, `NativeStopJournal.admit` | delete | Design row confirmed |
| 2 | `HostNativeTurn.claim_inbox` → `_inbound` (`host_native.py:157-188`), consumed by `claim_node_impl` through `MeivaContext.claim_native_inbox` (`agent/graph/claim/node.py:103`, `base/agents/context/__init__.py:286-296`) | delete the host claim. In the harness, `claim_native_inbox` drains the stdin queue without blocking | The context field and the claim node stay; only the provider changes. Empty drain ends the turn exactly as today |
| 3 | `_inbound` shaping: `quoted_context(with_attachment_note(...), host_chat_quote(...))` and the principal-to-source mapping (`host_native.py:166-188`) | host, before the frame is written | The frame carries the rendered text, `source` and the inbox uuid |
| 4 | `TimestampPolicy` (`host_native.py:459`, reply reading only) | harness-local, pure | Confirmed |
| 5 | `_poll_stop` / `_poll_interrupt` / `_claim_interrupt` / `_claim_stall` / `_seal_unwound` (`host_native.py:194-275`) over `NativeStopJournal` (`invocation/host_native_stop.py`) and the `host_native_admissions` / `host_native_stops` tables | `interrupt` input frame plus the harness's own stall guard, behind the existing `NativeStopAuthority` (`agent/runtime/native_contract.py`) | See gap G2: there is no generic harness stop record yet |
| 6 | `_settle` with `CheckpointSeal` → `HostTurnExecutor.commit_native_checkpoint` (`host_native.py:289-338`, `host_turn.py:761-768`) | the checkpoint transaction writes `consumed_inputs`; the host projects | See gap G1 |
| 7 | `HostTurnExecutor` native branches: `recover_startup` (`host_turn.py:414-418`), `reconcile` refusal (`:457-466`), `_settle` checkpoint check and quarantine (`:681-692`), `cooperative_cancel=native.__contains__` (`host_runtime/serve/process.py:174`) | delete | All in files the harness redesign is changing; see gap G1 |
| 8 | `read_native_host_reply` / `_chat_reply` via `build_timeline_items` (`host_native.py:340-365, 439-477`), used by `serve/process.py:150-158` | host reader over `meiva_harness.db`, read-only | Same code, different connection |
| 9 | `read_native_turn_messages` (`host_native.py:368-381`) for `extract_native_turn_usage` (`host_runtime/interactions/usage_ledger.py:287-298`) | read-only over `meiva_harness.db` | **new** row |
| 10 | `verify_native_host_checkpoint`, `native_import_head_digest` (`host_native.py:384-424`), used at boot by `verify_startup_session` (`host_runtime/history/resume.py:46-126, 212-233`) | read-only over `meiva_harness.db`; `_require_local_native_checkpoints` (`resume.py:78-92`) is deleted with the admissions | **new** row. No native import receipt exists on company-air (0 of 189) |
| 11 | `has_native_admission` callers: `host_turn.py:414, 457`, `settlement/recovery.py:203-205` (stop-note exclusion), `external/host_turn_interruption.py:177` (Antigravity guard), `resume.py:91` | delete | **new** row |
| 12 | `native_admission_seal` (`settlement/recovery.py:290-357`) reads `native_checkpoints` in agent.db | delete | **new** row |
| 13 | `RuntimeWriteLease` / `RuntimeIncarnation` derived from `request.generation` (`host_runtime/native.py:121-136`) | a per-process incarnation; no placement generation | **new** row. New code must not read placement generations |
| 14 | `shown_labels(executor.writes, …)` reads host.db / agent.db for the prompt label (`native.py:144-145`) | the input frame carries the shown label | **new** row: the harness may not open either database |
| 15 | `HostQuestions(executor.writes).read` for open questions in the standing prompt (`native.py:140-142`) | the input frame carries the open questions at delivery time | **new** row. E6 allows no new SDK call, so the host supplies them |
| 16 | `load_meiva_env` + `environment_field_reader` resolve `AgentSlices` defaults from a home `.env` (`native.py:333-336`) | the host resolves the slices once and writes them into the launch spec | **new** row |
| 17 | `_bind_native_model` reads the model key from `runner_provider_environment` or `native.key_file` (`native.py:250-284`) | the launch spec names the credential file; the harness reads only that | Design row confirmed |
| 18 | SDK disable list (`_UNAVAILABLE_SDK`, `_LEGACY_SDK`, `config.enable_sdk`, `native.py:62-68, 342-345`) | launch spec | **new** row |
| 19 | `HostSDKServer.register_native_child(turn, …)` per exec child (`native.py:176-187`, `host_runtime/sdk/host_sdk.py:210-216`) | `_register(agent, workspace, harness_pid)` once at spawn, held for the process life; exec children authenticate by ancestry (`host_sdk.py:233-288`), so `ParentFacts.host_sdk` registers nothing | Design row confirmed; `register_native_child` is deleted |
| 20 | `ParentFacts(environment, workspace, executable, source_root, (), node)` (`native.py:365`) and `SubprocessExecProcess` (`agent/graph/exec/process.py:46-80`) | built inside the harness from the launch spec and its own environment; the seam is unchanged, so E1 can swap in an Execution Host adapter | Confirmed |
| 21 | `HostedServiceResources`, `TurnCheckpoints`, `_GraphHooks`, `build_graph` (`native.py:71-100, 139, 189-214`) | harness-local, unchanged | Confirmed |
| 22 | `CommandCatalog.system(skills=names_under(home))` (`native.py:157-167`) | harness-local, home path from the launch spec | Filesystem only |
| 23 | Checkpoint schema and store (`agent/runtime/native/sqlite_checkpoint.py:44-60, 275`, `sqlite_saver.py:44-51`) in agent.db | same store on `meiva_harness.db`; `SQLiteCheckpointAccess` gets the harness's own connections and a `settle` that writes `consumed_inputs` | The access seam already fits |
| 24 | The one-shot `owner_native_*` → `host_native_*` renames (the deleted `agent_migration.py`) | done on every agent.db and deleted; a forward migration drops the tables | |

## Gaps that block the plan as written

- **G1. Native cannot leave `HostTurnExecutor` alone.** Every external harness is still a
  `HostTurnExecutor` turn: Claude runs as `harness.run_turn` under a claimed `host_turns` row,
  with steering for queued inputs. The timeline (`timeline_entries`), the latest reply, unread,
  the usage ledger, interrupt (`request_cancel`) and startup recovery all read `host_turns`.
  The projection that replaces it is steps 2, 5 and 9 of the external-CLI decision, and only the
  CLI-started turn (`host_cli_turns`) exists. A native-only projection would be a second one.
  Proposed: the native driver presents the same `run_turn` + steering contract Claude does, and
  leaves `HostTurnExecutor` with the other harnesses at step 9. Every native special case in it
  (row 7) is deleted. This needs the coordinator's decision, and it edits `host_turn.py`,
  `settlement/recovery.py` and `external/host_turn_interruption.py`, which the harness redesign
  owns.
- **G2. There is no generic harness stop record yet.** Rule 5 of the external-CLI decision (stop
  records and one System Note) is step 4 and is not built. Today a stopped turn settles
  `interrupted` through `note_turn_stop`, which skips native turns (`recovery.py:203-205`). Until
  step 4 lands, the native driver uses that same path without the native exclusion.
- **G3. The meizel contract cannot name sub-packages of `base`.** `[uses]` is an allow-list by
  package, so "may not import `base.agents.inbox.*`, `host_local` or the host db stores" needs a
  forbidden-import check of its own (an import-graph test, or a meizel feature).

## PR sequence

1. **n1-inventory** (this file). No code.
2. **n1-harness**: the `meiva_harness` package and process (launch spec, ARP stdio endpoint,
   `consumed_inputs`, local stop and stall guard, exit after drain), the host
   `MeivaHarnessDriver` (spawn with per-process SDK registration, frame writer, record check,
   read-only reply and usage readers), the two-phase checkpoint move at boot, and the
   forbidden-import check. Rows 1-23 land here, because the harness must own its database from
   its first release and the host must stop writing checkpoints in the same release.
3. **n1-delete**: forward migrations that drop `host_native_admissions` and `host_native_stops`,
   and deletion of `host_native.py`, `host_native_stop.py`, `host_runtime/native.py` and their
   tests and docs (`services/docs/agent_runner_side/checkpoint-writes.md`,
   `lifecycle/docs/host-local.md`).

## Production preflight

Read-only, with `mode=ro` (never `immutable=1`, which ignores the WAL and can miss a table that
was created after the last checkpoint). A `mode=ro` connection is an ordinary WAL reader: it
writes only its read mark in the `-shm` file, never the database or the WAL, and it is safe
while the host is writing as long as it runs as the host's user. On company-air, 2026-12-18:
189 `meiva` registry rows, 8019 agent databases, **0** with `native_checkpoints*`, **0** with
`host_native_*`, and no native agent has ever had an inbox row.
