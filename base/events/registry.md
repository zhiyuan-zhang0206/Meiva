# Meiva event name registry

> This document is **generated**: produced by `scripts/codegen/gen_event_registry.py` from
> the `EVENTS` registry in `base/events/contract.py`, merged from the domain modules of
> `base/events/declarations/` (since 2026-08-08, R2-C).
> Hand edits are flagged as drift by the pre-commit `events-registry-fresh` hook.
> Inventory method and history: see §8.

> **Terminology (aligned to the OTel 2026 model on 2026-08-06, task #898)**: `kind` is
> the old name — in the unified event model every event is a named LogRecord, and the
> name field is OTel `event.name` (code and the DB column are unified as
> `event_name`). Each entry in this document = one `event_name` value; the SSE-side
> discriminator is called `role` (§5, live projection, not persisted).

**The registry is the single source of truth for event_name** (the `EVENTS` in
`base/events/contract.py`). A new event = one `EventSpec` in its domain module under
`base/events/declarations/` (`telemetry.emit` fails fast on unregistered names); the tables in this document are
generated from it and never hand-synced. event_names that violate the naming rules
(§6) must not enter code.

---

## 0. Quick overview

| mechanism | table/channel | destination |
|------|------|------|
| audit (category=audit) | `events` | event stream |
| telemetry (category=telemetry) | `events` | event stream |
| log (category=log) | `events` | event stream |
| file-only (destination=file) | file log | file only (not the stream) |
| SSE live | Redis → frontend (not persisted) | live projection |

All persistent events land in the unified event stream (`category` distinguishes
audit / telemetry / log). The four legacy mechanisms under the unified event model
(in one sentence): **audit = the category=audit part of the event river;
telemetry + log = the category=telemetry + log parts; SSE = a live projection of the
latest drops of the event river; OTel trace = the call-chain view of the event
river** (trace_id ties them together). Full treatment in
[event-system design decision](../../docs/decisions/observability/events/2026-08-04-event-system-design.md).

---

## 1. Category split

The unified model's `category` field drives query permissions and
monitoring alerts (design doc §5):

| category | what it is | destination |
|----------|--------|---------|
| `audit` | business-operation facts: who did what to whom (spawn/message/task/status) | `events` |
| `telemetry` | runtime observations: token, turn, exec, node, health, delivery | `events` |
| `log` | bare log lines (logger calls without event=) | `events` |

SSE roles are not persisted and have no retention concept — live projection; OTel
spans go through the trace channel (30d).

---

## 2. Audit events

**Meaning convention**: category=audit rows are append-only operation audits, one row
= one agent operation fact. `source` (who triggered: `agent:N` / `user` / `system` /
`self`) and `target_agent_id` (against whom) are the two key audit dimensions, queried
more often than payload. Payload keys other than those listed have no Pydantic model
(display-surface use; see the payload tiering rules in `base/telemetry/audit_events.py`).
Emit sites and consumers: see the comments at each emit point.

| event_name | meaning | tier | key payload fields | destination |
|------|------|------|-----------------|------|
| `spawn` | new agent born | business | machine, fork_from, fork_checkpoint | events |
| `fork` | agent forked from another | business | — | events |
| `send_message` | message sent to an agent | business | — | events |
| `terminate` | agent terminated | business | — | events |
| `agent_release` | agent resources released by explicit operator action | business | — | events |
| `restart` | agent restart initiated | business | — | events |
| `interrupt` | running turn interrupted | business | — | events |
| `resurrect` | terminated agent woken | business | — | events |
| `transfer` | agent transferred to another machine | business | from_machine, to_machine, files_transferred, bytes_transferred, killed_shell_sessions | events |
| `compact` | agent context compacted | business | — | events |
| `circuit_breaker` | heartbeat circuit breaker opened — a permanent provider rejection stopped background model re-fires until the cause is corrected | business | — | events |
| `exit` | agent process exited | business | — | events |
| `label_change` | agent label changed | business | — | events |
| `skill_invoked` | skill invoked by an agent | business | — | events |
| `computer_action` | computer-use desktop action (executed or refused) | business | action, app, outcome, error, coords, path, task_id, target_host | events |
| `env_write` | official .env config write (actor and keys; old/new values for non-sensitive fields stay in the local record; sensitive values never recorded) | business | — | events |
| `env_unauthorized_write` | out-of-band .env modification detected (no official write recorded) | anomaly | — | events |
| `computer_session_start` | computer-use task session opened (first action with a task_id) | business | task_id, first_tool, first_action_at | events |
| `computer_session_end` | computer-use task session closed (idle timeout) | business | task_id, action_count, first_action_at, last_action_at, outcome | events |
| `lifecycle_request` | a CLI process asked meiva-root to change unit state — the verb, the units and the caller block (pid/argv/host/operation), recorded when the request is sent rather than when it succeeds, so an operator stop or start is attributable after the fact | business | verb, units, operation_id, caller, head_sha | events |
| `lifecycle_result` | the operator command that asked meiva-root to change unit state finished — the verb, the units, its outcome and how long it held — recorded after the last request settled, so a stop that nothing restarted is bracketed by facts (a request with no clean result, or a result whose head_sha equals the next start's) instead of being inferred from log absence (task #5464) | business | verb, units, outcome, seconds, operation_id, head_sha | events |

## 3. Telemetry events (category=telemetry)

Telemetry-side event name resolution (`base/telemetry/process_logging.py`): **explicit `event=` →
default `"log"`**. Payload = logger extra fields + `msg`
(formatted full text) + exception traceback. `(SQL)` marks writes that bypass loguru and
write SQL directly — annotated in the registry doc field. Emit sites and
consumers: see the comments at each emit point.

A telemetry or log event is stored in Loki (seven days) only; no event is kept in Postgres.

| event_name | meaning | tier | key payload fields | family | destination |
|------|------|------|-----------------|----|------|
| `plugin_load_failed` | enabled plugin skipped because it failed to load (fail-soft) | anomaly | plugin, error | — | events |
| `heartbeat_nudged` | heartbeat reminder | noise | idle_minutes | — | events |
| `heartbeat_backoff_raised` | no-op nudge backoff level raised | noise | level, interval_seconds | — | events |
| `heartbeat_backoff_reset` | nudge backoff reset by real inbound or pause | noise | previous_level, reason | — | events |
| `machine_probe_failed` | agent-runner machine unreachable — one event per failed liveness probe | anomaly | machine, consecutive_failures, agent_count, carries_service | — | events |
| `machine_agent_host_down` | machine answers its status probe but its agent host is not running — one event per liveness pass | anomaly | machine, agent_count, carries_service | — | events |
| `machine_stopped_too_long` | host stopped longer than its maintenance window — one event per liveness pass | anomaly | machine, stopped_for_s | — | events |
| `dangling_tool_pairing_repaired` | dangling tool pairing repaired | anomaly | — | — | events |
| `delta_read_compat` | delta-written checkpoint messages reconstructed for a plain reader (task #3180 transition layer) | noise | — | — | events |
| `sdk_call` | SDK call metering | noise | fn, duration, sample_rate, detail | — | events |
| `sdk_sampling_refresh_unfinished` | SDK sampling refresh worker retained after the finite shutdown wait | anomaly | — | — | events |
| `plugin_activation` | a plugin injection surface fired (hook / wrap / prompt section) | noise | plugin, surface, identifier, detail, model | — | events |
| `heartbeat_paused` | heartbeat paused | observation | duration_s | — | events |
| `shell_ttl_renewed` | shell TTL deadline renewed | observation | session_id, ttl_s, prev_expires_at, new_expires_at | — | events |
| `screen_capture_notify_failed` | screenshot notify failed | anomaly | — | — | events |
| `delta_message_suffix` | message history write-body transfer and retained suffix counts; excludes snapshot seed | noise | thread_id, checkpoint_ns, checkpoint_id, candidate_writes, fetched_rows, fetched_bytes, body_batches, retained_writes, reset_found | — | events |
| `db_pool_acquire_timeout` | db pool acquire timeout; host-level, no agent_id: the pool is shared by every agent the process hosts and a borrow carries no agent, so it is attributed by machine | anomaly | — | — | events |
| `db_pool_acquire_slow` | db pool acquire slow; host-level, no agent_id: the pool is shared by every agent the process hosts and a borrow carries no agent, so it is attributed by machine | anomaly | name, elapsed, slot_wait_ms, check_ms, check_attempts, pool_size, pool_available, requests_waiting, connections_errors | — | events |
| `db_pool_restore_timeout` | db pool restore timeout; host-level, no agent_id: the restore runs on a pooled connection shared by every agent the process hosts, so it is attributed by machine | anomaly | name, budget_ms, elapsed_ms, ended_by | — | events |
| `checkpoint_write_failed` | checkpoint write failed | anomaly | — | — | events |
| `trace` | otel span export | noise | — | — | events |
| `history_dump` | pre-compact history dumped to workspace | noise | — | — | events |
| `passive_recall` | passive memory recall | noise | body, search_ms, injected | — | events |
| `skill_recall` | skill recall | noise | candidates, offered, stage, outcome, latency_ms, work, reason | — | events |
| `hook_timing` | hook-runner pass — per-hook wall durations, attributing a slow before_llm / before_exec node to its hooks from events alone | noise | hook_ms | — | events |
| `last_msg` | last-message check | noise | — | — | events |
| `pty_transcript` | a pty session's transcript append failed (full disk, closed fd); the session keeps running with an incomplete transcript | anomaly | — | — | events |
| `status_change` | agent status transition — both telemetry (loguru) and audit (audit_events) sides emit this name | noise | from, to, unapplied_handoff_receipt, reason, admission_attempt_id, runtime_owner, runtime_generation, write_lease_id, write_lease_machine, write_lease_harness, write_lease_epoch, write_lease_session_id, runtime_activation_version | — | events |
| `turn_fault_lost_inbound` | a harness turn faulted before producing any text; the inbounds that started it were consumed and are never redelivered | anomaly | harness, turn_key, inbound_ids, reason | — | events |
| `inbound_consumed_unknown` | a claimed inbound was consumed without knowing whether its work ran (host crash / aborted turn); the row is marked in its payload and is never redelivered — this event is the only record of what was lost | anomaly | inbound_id, kind, age_s, content_preview | — | events |
| `delivery_stalled` | delivery backlog | anomaly | inbound_id, age_s | — | events |
| `exec` | execute_code succeeded | observation | body, ok, duration_seconds | — | events |
| `exec_failed` | execute_code failed | anomaly | exc_type, body | — | events |
| `exec_envelope` | exec envelope transfer cost (size + serialize time) — request snapshot / result delta | observation | envelope, op, size_bytes, serialize_ms | — | events |
| `exec_child_boot` | exec child bootstrap duration before agent-authored code | noise | duration_ms | — | events |
| `exec_child_boot_failed` | exec child crashed before running the agent's code (bootstrap-class failure) | anomaly | exc_type, exc_msg | — | events |
| `exec_cancelled` | execute_code cancelled | anomaly | — | — | events |
| `exec_timeout` | execute_code timed out | anomaly | — | — | events |
| `exec_node_timeout` | node-level timeout | anomaly | — | — | events |
| `exec_subprocess_killed` | exec child survived the signal grace period and was SIGKILLed | anomaly | pid, grace | — | events |
| `exec_memory_guard_killed` | the host memory guard killed the largest exec process domain at critical system memory pressure | anomaly | agent_id, pid, footprint_bytes, running, pressure | — | events |
| `exec_memory_guard_skipped` | the host memory guard found critical pressure but the largest exec sat at or below the relief floor, so it killed nothing | observation | agent_id, pid, footprint_bytes, floor_bytes, running, pressure, free_swap_bytes | — | events |
| `code` | LLM generated code block | noise | body, ok, duration_seconds | — | events |
| `text` | LLM text output | noise | — | — | events |
| `frontend_interaction` | tracked frontend interaction (click / page view / settings change) | noise | page, element, session_id, key, value, geometry_incident, geometry_phase, geometry_reason, geometry_elapsed_ms, geometry_layout_height, geometry_visual_height, geometry_visual_scale, geometry_html_inline_height, geometry_html_height, geometry_body_height, geometry_shell_height, geometry_shell_bottom, geometry_composer_height, geometry_composer_bottom | — | events |
| `sse_drop` | SSE event dropped | anomaly | kind, n | — | events |
| `alerts` | alert webhook heartbeat — epoch seconds of the last watchdog alert the webhook accepted | noise | last_ingest_timestamp_seconds | — | events |
| `gateway_latency` | gateway endpoint latency — 60s aggregate per route (p50/p95/p99/max/count) | noise | route, p50_ms, p95_ms, p99_ms, max_ms, count | — | events |
| `staged_upload_received` | one staged-upload request finished: body bytes, body receive time, entry path (Cloudflare colo or direct), status | noise | route, status, body_bytes, content_length, receive_ms, after_ms, total_ms, via_cloudflare, cf_colo, cf_connecting_ip, host | — | events |
| `workspace_file_served` | one workspace file raw read finished: status, range, bytes, time to headers and to the last body byte, forwarded or local, entry path | noise | status, range, conditional, remote, body_bytes, content_length, completed, ttfb_ms, upstream_ms, body_ms, total_ms, via_cloudflare, cf_colo, host | — | events |
| `sse` | gateway SSE lifecycle — active connections by mode plus open/close counters | noise | mode, active_connections, opened, closed | — | events |
| `gateway_process` | gateway process CPU, resident memory, and open file descriptors (60s sample) | noise | cpu_percent, rss_bytes, fd_count | — | events |
| `gateway_event_loop` | gateway event-loop maximum callback lag and slow ticks (60s window) | noise | lag_ms, slow_ticks | — | events |
| `auth401_rejected` | gateway auth-401 rejections in the 60s window (aggregate count) | noise | count | — | events |
| `agent_registry` | agent registry max id — the agents-table high-water mark (absolute state, 60s sample) | noise | max_id | — | events |
| `memory_search_stats` | memory search store rows + last save duration (absolute state, 60s sample) | noise | rows, last_save_seconds | — | events |
| `memory_index_patrol` | memory indexer patrol pass — paths still behind, consecutive failures, over-limit flag | noise | pending_paths, consecutive_failures, over_limit, last_success_at | — | events |
| `upload_delivery_held` | a delivered upload batch was held after a permanent copy failure or its last copy attempt; nothing retries it and the person has to upload again | anomaly | agent_id, batch_id, reason | — | events |
| `gate_auth_probe_failed` | gate auth probe failed — carries the classification (auth/timeout/network/application) and exception shape | anomaly | category, exception_type, exception_value, status, latency_ms | — | events |
| `chrome_page_ttl_renewed` | Chrome page TTL deadline renewed via the renew_page tool; attributes carry page_id, target_id, ttl_s, new_expires_at | observation | — | — | events |
| `browser_mcp_exit` | a browser-mcp daemon generation ended; attributes carry reason (stopped | upstream_exited | probes_unanswered | call_timeout_unanswered | call_timeouts_repeated); stopped is a service stop or update, every other reason is an upstream death the root restarts | observation | — | — | events |
| `memory_search_rerank` | memory-search rerank skipped candidate notes it could not read; they are ranked out of this search | anomaly | — | — | events |
| `host_stale_running_settled` | hosted boot settle restored rows a previous host instance left running without a task (crash / kill -9); carries n = rows settled | noise | — | — | events |
| `host_dispatcher_subscribed` | hosted dispatcher subscribed to the inbound wake pattern | noise | — | — | events |
| `host_dispatcher_reconnect` | hosted dispatcher's wake subscription dropped — reconnecting (wakes published while down are not replayed; the periodic pending scan finds them); host-level, no agent_id: one subscription serves every hosted agent | noise | — | — | events |
| `host_dispatcher_reconnect_exhausted` | hosted dispatcher's wake subscription failed repeatedly without completing a read — exiting for supervisor recovery; carries the consecutive failure count and the last exception type; host-level, no agent_id: one subscription serves every hosted agent | anomaly | — | — | events |
| `host_dispatcher_scan_failed` | hosted dispatcher's durable pending scan failed; the wake subscription remains open and attributes carry the next scan backoff_s; host-level, no agent_id: the scan covers every hosted agent | anomaly | backoff_s | — | events |
| `host_dispatcher_restart_required` | a hosted turn refused its bounded cancellation after a stall — the dispatcher is exiting for supervisor recovery | anomaly | — | — | events |
| `host_dispatcher_bad_channel` | hosted dispatcher ignored a wake whose channel name carried no agent id | anomaly | — | — | events |
| `host_config_rejected` | a hosted wake was consumed without a turn because the agent's stored model config cannot build (unknown model or missing provider key) — logged once per stored config state (fingerprint); the pending inbound is kept until the overlay is fixed | anomaly | — | — | events |
| `host_config_normalized` | a hosted wake bound a stored llm_model pin as its registered fallback because the registry has withdrawn the pinned model — the turn and its usage attribution run on the fallback; logged once per stored config state (fingerprint) | anomaly | — | — | events |
| `spawn_config_normalized` | a spawn request's config_overlay carried a withdrawn llm_model — the gateway settled it to the registered fallback before the row was created, and the response carries the receipt (requested, resolved) | anomaly | — | — | events |
| `spawn_overlay_model_normalized` | the spawn row INSERT settled a withdrawn llm_model in the overlay to its registered fallback — the last-mile guard for client paths that compose the map outside the gateway preflight | anomaly | — | — | events |
| `host_turn_crashed` | a hosted turn task raised — the task is dropped and the next wake retries from the checkpoint; neighbours are unaffected. Carries exception_type, plus config_fingerprint when the stored config was read before the failure | anomaly | — | — | events |
| `host_agent_prepared` | the host built an agent's per-agent runtime (chat model + startup reconcile) on a cold path — carries duration_ms and a reason of cold / config_changed / evicted, so a wake that pays the cold cost is distinguishable from one that does not, and a cache thrashing on config churn is visible as reason mix | noise | — | — | events |
| `host_started` | the hosted agent-runner finished process-scope boot and its dispatcher is live | noise | — | — | events |
| `host_exit_draining` | a SIGTERMed agent-host closed admission and gave every running turn a lifecycle command: a system:restart inbound it wrote, or the unfinished restart/terminate the agent already had; carries both counts, the drain budget and how many turns it now waits for | observation | — | — | events |
| `host_exit_drained` | every turn a SIGTERMed agent-host waited for ended within the drain budget — at its restart, or before reaching it, in which case the restart stays pending for the next host | noise | — | — | events |
| `host_exit_drain_timeout` | a running turn did not settle within the SIGTERMed agent-host's drain budget and is cancelled; carries the agent, its last turn activity and the restart inbound through which the next host wakes it | anomaly | — | — | events |
| `host_exit_restart_failed` | a SIGTERMed agent-host wrote no restart for a running turn: the write failed, or the drain deadline passed first; the turn is still waited for, and without the restart a turn cut short is not woken again until new input arrives | anomaly | — | — | events |
| `host_exit_repeated` | a further SIGTERM reached an agent-host already draining; it is ignored | noise | — | — | events |
| `host_stdout_log_rotated` | the hosted daemon rotated its raw stdout transcript at the size ceiling (task #2356) — carries size and ceiling; a crash storm shows up as repeated rotation events instead of an unbounded file | noise | — | — | events |
| `host_turn_uncancellable` | a hosted turn did not unwind after being cancelled — it is blocked where asyncio cannot interrupt it (a C call), so the host stopped waiting and exited. Carries the agent, how long the cancel was pending (waited_s), and the agent's real activity clock (last_active_at / idle_s from agents_meta, NOT the /api/agents field of the same name, which is MAX(inbound_messages.created_at) and goes stale during long turns — issue #183) so a slow shutdown is distinguishable from a genuine wedge. The turn resumes from its checkpoint on restart. Process mode had no equivalent because SIGKILL always lands | anomaly | — | — | events |
| `host_turn_stall_timeout` | the hosted stall guard aborted a graph.ainvoke whose turn clock (base/agents/observation/turn_progress.py: node enters + completed LLM steps) was silent past MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS (turn activity = node enter, completed LLM step, streamed chunk) — the turn-level injection guard of task #2417. The invocation was cancelled and unwound; the row settles to idling; the next wake resumes from the checkpoint | anomaly | — | — | events |
| `host_turn_stall_uncancellable` | a stalled invocation that had been cancelled for the bounded unwind window REFUSED to unwind (blocked where asyncio cannot interrupt it — a C call). The host cannot fix this in-process: it signals a daemon restart so the supervisor recovers the turn from its checkpoint | anomaly | — | — | events |
| `host_turn_corpse_marked` | a hosted turn crashed and its first unresolved failure was recorded as last_turn_fatal_at | anomaly | — | — | events |
| `corpse_stamp_failed` | the host could not record last_turn_fatal_at after a turn crashed | anomaly | — | — | events |
| `host_database_beat_failed` | the agent host's database beat failed — the database probe timed out or the pool was unreachable; carries the consecutive failure count, the limit and whether this failure ends the host. One event per failure, and only from the beat: a log line that merely mentions the words is not this event; host-level, no agent_id: the beat belongs to the host process | anomaly | machine, pool, failures, limit, will_exit, error | — | events |
| `host_database_beat_recovered` | the agent host's database beat succeeded again after failing; carries how many consecutive failures it cleared, so the retry result is on the record and not only implied by the absence of further failures; host-level, no agent_id: the beat belongs to the host process | noise | machine, pool, failures_cleared | — | events |
| `host_turn_stall_aborted` | a hosted turn task ended after its no-progress abort: the invocation unwound and was dropped; the runtime was discarded by run_turn, so the next wake re-runs the startup reconcile before resuming from the checkpoint | anomaly | — | — | events |
| `host_admission_wait_exceeded` | a hosted turn has queued at the host admission gate (MEIVA_HOST_MAX_CONCURRENT_TURNS) for at least MEIVA_HOST_ADMISSION_WAIT_ALERT_SECONDS — carries the agent, its current wait, the limit and the queue depth; reported once per wait episode. Queueing is the configured memory/runtime trade-off working, not an error; a wait this long means the queue is backing up (raise the limit or inspect the turns holding slots). The wait is exempt from stall cancellation — cancelling it would only re-queue it at the tail | anomaly | — | — | events |
| `inbound_reconcile` | claimed inbounds consumed after interruption | noise | — | — | events |
| `launchd_retirement` | launchctl print still lists a job after its bootout; the retired job keeps running the code it was loaded with while its plist is already gone | anomaly | — | — | events |
| `workspace_hygiene_reminded` | agent-host scanned an agent's local workspace after a normal turn settled to idle, found one or more non-excluded directories above workspace_hygiene_max_items_per_dir past cooldown, and enqueued a workspace_hygiene system_note; carries overflow_dirs, top_dir and top_count | observation | — | — | events |
| `workspace_hygiene_check_failed` | the best-effort post-turn workspace hygiene check raised after a hosted turn settled to idle; logged and ignored so turn settlement and the agent's next wake stay unaffected | anomaly | — | — | events |
| `personal_dream_reminded` | agent-host inspected an agent's local `<workspace>/memory/` after a normal turn settled to idle, matched Personal Self-Dream capacity or active-change criteria past cooldown, and enqueued a personal_dream system_note; carries reason, index_lines and file_count | observation | — | — | events |
| `personal_dream_check_failed` | the best-effort post-turn personal Self-Dream check raised after a hosted turn settled to idle; logged and ignored so turn settlement and the agent's next wake stay unaffected | anomaly | — | — | events |
| `recovery_breaker_active` | periodic fleet count of agents halted by the recovery circuit breaker; emitted only while the count is positive | anomaly | count | — | events |
| `node_enter` | LangGraph node entered — sink-filtered out of the event stream (PR #1758); log files only | noise | — | — | file |
| `node_exit` | LangGraph node exited | noise | count, nodes | — | events |
| `service_started` | gateway/daemon started | noise | name, pid | — | events |
| `halt` | turn stopped (idle/compact/system) | noise | body | — | events |
| `agent_spawned` | agent process started | observation | spawner, forked_from | — | events |
| `wake_degraded` | RedisInboundListener wake path degraded (instant pub/sub wake off) | anomaly | — | — | events |
| `wake_restored` | RedisInboundListener wake path recovered (clean consume restored instant wake) | noise | — | — | events |
| `launch_failures` | this start could not read the launch-failure report, so the unlaunched sessions it recorded stay unreported to the rollout aftermath block | anomaly | — | — | events |
| `harness_interrupt` | an external harness turn was interrupted; the adapter's settle answer is carried as it came back | noise | agent_id, settled, turn_id | — | events |
| `harness_interrupt_failed` | interrupting an external harness turn raised; the durable interrupt row stays pending and claim dispatches it again on the next pass | anomaly | — | — | events |
| `harness_delivery_pool_timeout` | delivering the inbox to an external harness could not borrow a database connection; nothing was reserved and the same attempt is made again after a short wait | anomaly | — | — | events |
| `harness_unsettled_outcome_failed` | an invocation failed and the outcome of the inputs it had handed to the harness could not be recorded; they stay claimed and the next harness turn reconciles them against the harness's record | anomaly | — | — | events |
| `harness_input_reconciled` | an input handed to an external harness and never acknowledged was judged against the harness's own durable record: in_context settles it, not_found returns it to the queue to be delivered again, persisted_undelivered leaves it claimed for the harness to deliver | noise | — | — | events |
| `harness_reconcile_failed` | the harness has no durable record to ask about inputs handed to it (no session record or file), or its session could not be retired first, or a record that exists could not be read; nothing is guessed: the inputs are consumed with the uncertainty marker, or, when an existing record could not be read, left claimed for the next wake | anomaly | — | — | events |
| `harness_event_stale` | a frame of an earlier harness process arrived after a later generation began and was dropped before it could settle an input or end a turn | noise | — | — | events |
| `agy_acp_startup` | an Antigravity ACP process completed startup, with elapsed milliseconds for spawn, initialize, session/new or session/load, and session/set_model | observation | resumed, spawn_ms, initialize_ms, open_session_ms, set_model_ms, total_ms | — | events |
| `agy_acp_attribution_degraded` | an Antigravity ACP prompt reached its attribution deadline after completion and settled with only attributed output | anomaly | turn_id, unresolved_rows, pending_frames | — | events |
| `agy_acp_timer_reply_expired` | Antigravity detached timers reached their reply deadlines and released process keepalive | anomaly | timer_count, foreground_active | — | events |
| `harness_input_requeued` | an external harness refused an input or declared it lost; the inbound went back to the queue at its original position and is delivered again | noise | — | — | events |
| `harness_close_settled` | an external harness session closed and none of its observed processes survived | noise | harness, agent_id, waited_ms | — | events |
| `harness_close_unobserved` | an external harness session closed without ever observing its process tree; the close answers unknown, not settled | noise | harness, agent_id | — | events |
| `harness_close_residue` | closing an external harness session left processes running after the settle window | anomaly | harness, agent_id, remaining, waited_ms | — | events |
| `harness_close_residue_gone` | every process a failed harness close left running has exited, so the agent's next session is admitted | noise | — | — | events |
| `harness_close_failed` | closing an external harness session raised | anomaly | — | — | events |
| `harness_close_failures` | external harness session closes raised while the agent host was running; host-level, no agent_id: one count over every hosted agent's closes | anomaly | — | — | events |
| `harness_exit_record_failed` | a harness session closed cleanly but its child exit status could not be written; the agent row keeps what it had and NULL still means never observed | anomaly | — | — | events |
| `harness_usage_uncertain` | an external harness reported incomplete or ambiguous usage, so the turn carries observed counters without an exact accounting row | anomaly | — | — | events |
| `harness_usage_log_failed` | an external harness turn finished but its usage could not be priced; the reply stands and the accounting row for that turn is missing | anomaly | — | — | events |
| `harness_control_not_shown` | a control event of a harness whose timeline is its CLI record (an unconfirmed cancellation) has no place on that timeline and is logged instead | anomaly | — | — | events |
| `runtime_timeline_timing_coverage` | host runtime timeline coverage for one turn, including matched observations and file-derived times | observation | — | — | events |
| `runtime_timeline_untimed_record_rows` | count of record seal candidates without host observations or bounded file times | observation | — | — | events |
| `runtime_publication_unattributed` | visible runtime reply rows held for missing or ambiguous publication attribution | anomaly | — | — | events |
| `runtime_harness_switch_failed` | a harness switch command ended with a failed receipt and kept the current harness | anomaly | — | — | events |
| `runtime_harness_switch_gap` | a harness switch preserved the verified history cut and reported an unprocessed range | anomaly | — | — | events |
| `harness_live_timeline_failed` | the live read of a harness's CLI record for the running turn failed; the next read tries again | anomaly | — | — | events |
| `harness_record_not_found` | a harness is running but its CLI record file was not found, so nothing of the turn reaches the timeline yet | anomaly | — | — | events |
| `harness_record_unreadable` | a harness session's record file is there but in a form the reader does not read, so the timeline is empty | anomaly | — | — | events |
| `harness_record_row_unread` | a row of a harness CLI's record has a kind the reader does not know and is skipped; reported once for each kind per process; host-level, no agent_id: the report is deduplicated across every agent the process reads records for | anomaly | — | — | events |
| `harness_timing_ambiguous` | native reasoning timing has ambiguous record identities; those measurements remain unknown | anomaly | count | — | events |
| `harness_timing_collection_failed` | native reasoning timing could not be collected; provider execution and the original record remain available | anomaly | — | — | events |
| `harness_timing_record_unavailable` | the native timing record could not be located; provider execution is unchanged | anomaly | — | — | events |
| `harness_timing_unreadable` | the native timing sidecar is unreadable; the original record remains readable with unknown timing | anomaly | — | — | events |
| `harness_reply_key_conflict` | a reply's publication key already names other content; the publication is left as it was | anomaly | — | — | events |
| `harness_timeline_inputs_unmatched` | inputs in a harness's CLI record match no inbox row within the row cap the read scans; they are not shown | anomaly | — | — | events |
| `harness_registration_renewal_failed` | an external harness session could not renew its registration | anomaly | — | — | events |
| `harness_registration_unreadable` | a harness registration row could not be read during the sweep and is left in place | anomaly | — | — | events |
| `handoff_instructions_file_failed` | the handoff instructions could not be saved to the agent's workspace; the first message carries no pointer to the file, so the agent cannot re-read its instructions after a compaction | anomaly | — | — | events |
| `harness_notice_failed` | an unsolicited provider report could not be written as an inbound; the report is lost and the agent that was waiting on it is never told | anomaly | — | — | events |
| `harness_background_work_lost` | an external harness CLI process was replaced while it held background work (a command, a sub-agent, a timer); the agent's next input carries a note naming what was lost | observation | — | — | events |
| `harness_background_work_evicted` | the host evicted a hosted runtime whose external CLI still held background work, because the cache was over its size bound with nothing idle left to evict; its next input carries a note naming what was lost | anomaly | — | — | events |
| `agy_subagent_descriptor_unreadable` | an Antigravity sub-agent descriptor file was not the recorded shape, so that sub-agent's text and tool calls are not shown on the timeline; the turn is unaffected | observation | — | — | events |
| `harness_quota_exhausted` | an external harness turn aborted on quota exhaustion or rate limit before delivering a reply; triggering inbox messages were returned to pending and the agent halted until a new message | anomaly | harness, model, requeued_inbound_ids, requeued_count, reason | — | events |
| `harness_turn_stalled` | an external harness sent no event past the stall threshold while an input or a turn was unsettled; the session was retired, unanswered inbox messages were returned to pending and the agent halted until a new message | anomaly | harness, model, silent_seconds, stall_seconds, requeued_inbound_ids, requeued_count, reason | — | events |
| `llm_usage` | LLM call metering | observation | model, calls, in_total, out_total, cache_read, cache_write_5m, cache_write_1h, cache_write_30m, reasoning, latency_ms, decode_ms, cost_usd, price_miss, price_hit, price_out, price_write_5m, price_write_1h, price_write_30m, unpriced, usage_kind, attribution, source, parent_call_id, call_id, occurred_at, provider_request_id, cost_usd_exact, complete | — | events |
| `turn_end` | one turn finished | observation | ok, duration_seconds, ended_with, ended_with_reason | — | events |
| `turn_end_declaration_rejected` | an agent's turn-end declaration was refused (recorded as invalid); the turn continued | anomaly | raw_ended_with, raw_ended_with_reason, problem | — | events |
| `llm_usage_metering_failed` | direct model call accounting failed (the call ran; its llm_usage row is dropped) | anomaly | model, error_type, failures | — | events |
| `llm_usage_ledger_write_failed` | synchronous LLM usage commit failed | anomaly | call_id, reason, error_type, failures | — | events |
| `runtime_usage_receipt_conflict` | two usage reports for the same runtime call disagree with its frozen evidence | anomaly | agent_id, receipt_id | — | events |
| `llm_usage_unpriced` | a completed LLM call had no price in the catalog (unknown model or a missing cache-write rate) | anomaly | model, cause, missing_classes | — | events |
| `llm_turn_aborted` | turn aborted after retries | anomaly | error_class, provider, status, context_overflow, cause | LLM_ERROR | events |
| `recovery_breaker_halt` | recovery circuit breaker tripped — consecutive permanent provider rejections halted automatic recovery until a fresh chat or operator recovery (task #3617) | anomaly | — | — | events |
| `compact_turn_aborted` | turn aborted because compaction failed | anomaly | — | — | events |
| `llm_provider_error` | LLM provider failure | anomaly | error_class, provider, status, error_type, fatal, billing, vendor, model | LLM_ERROR | events |
| `thinking_block_sanitized` | thinking block sanitized | noise | — | — | events |
| `llm_cancelled` | LLM call cancelled | anomaly | — | — | events |
| `compaction_completed` | applied context compaction size reduction and completed count | noise | compact_kind, reminder_shown, compactions, history_chars, summary_chars, summary_history_ratio | — | events |
| `compact_request` | compact requested | noise | — | — | events |
| `auto_compact` | auto-compact | noise | — | — | events |
| `compact_reminder` | compact reminder | noise | — | — | events |
| `circuit_breaker_open` | heartbeat circuit breaker opened | noise | — | — | events |
| `circuit_breaker_closed` | heartbeat circuit breaker closed | noise | — | — | events |
| `heartbeat_circuit_open` | heartbeat consumed while the breaker is open | noise | — | — | events |
| `compact_boundary_stamp` | compact boundary stamp failed (segment anchor not recorded) | noise | — | — | events |
| `open_questions_unavailable` | an agent's open questions could not be read; the list was left out of its context | noise | — | — | events |
| `llm_retry` | LLM retry sequence completion | observation | outcome, duration_seconds | — | events |
| `reply_suggestion_gate` | reply suggestion gate probability | noise | — | — | events |
| `reply_suggestion_gate_failed` | reply suggestion gate call failed | anomaly | — | — | events |
| `reply_suggestion_model_key_missing` | reply suggestion model has no provider key, suggestions degrade to none | anomaly | — | — | events |
| `reply_suggestion_draft_failed` | reply suggestion draft call failed | anomaly | — | — | events |
| `reply_suggestion_draft_rejected` | reply suggestion draft empty or too long | noise | — | — | events |
| `harness_cli_update_round` | one external harness CLI update round — status, updated/failed counts, and outcome details | observation | status, updated_count, failed_count, reason, outcomes | — | events |
| `claude_auth_keepalive_round` | one Claude Code login keepalive round — status, the reason it did not succeed, and the keepalive command's exit code | observation | status, reason, exit_code | — | events |
| `agent_watch_round` | one agent-watch round — duties judged, silent, woken, and unreadable | observation | watched, silent, sent, blind | — | events |
| `ci_usage_daily` | daily CI-minute reconciliation totals (C9) | observation | day, window_start, window_end, runs, attributed_runs, unattributed_runs, total_minutes, attributed_minutes, linux_minutes, macos_minutes, appended_runs, est_usd | — | events |
| `runtime_invariant_watch_round` | one runtime-invariant-watch round — heartbeat plus active and newly confirmed I4/I6a/I6b/I7 counts | observation | rounds, checked_streams, active_violations, confirmed_i4_count, confirmed_i6a_count, confirmed_i6b_count, confirmed_i7_count, i4_count, i6a_count, i6b_count, i7_count, confirmed_new, delivery_exhausted, notified, notify_failures | — | events |
