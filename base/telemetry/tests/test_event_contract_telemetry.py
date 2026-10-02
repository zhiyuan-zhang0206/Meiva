"""The telemetry whitelist is the event contract's telemetry projection."""

from __future__ import annotations

from base.events.contract import payload_keys, telemetry_events


def test_category_projection_matches_telemetry_whitelist() -> None:
    """The derived `_TELEMETRY_KINDS` (telemetry.py) must equal the registry's
    telemetry projection — 106 names (2026-08-21 PR3 removed the thread
    backend's exec_thread_stuck / exec_thread_unreapable — 81 baseline +
    frontend_interaction 2026-08-09 + gateway_latency an earlier Task + the
    three CAS-race kinds from an earlier Task: claim_cas_lost,
    claim_cas_lost_exit, idle_cas_lost + history_dump an earlier Task +
    plugin_activation an earlier issue + the seven hosted-runner kinds
    (future/infra/agent-runner-as-server.md): host_dispatcher_subscribed,
    host_dispatcher_reconnect, host_dispatcher_scan_failed, host_dispatcher_bad_channel, host_turn_crashed,
    host_agent_prepared, host_started, host_turn_uncancellable) + the two
    labeler validity kinds from an earlier issue: label_generate_rejected,
    label_generate_retired + exec_subprocess_killed (an earlier issue, the
    SIGKILL-after-grace outcome of the exec subprocess) + task_reminder_digest
    and task_escalation (an earlier Task P2) + loki_query_budget (the local
    gateway-to-Loki admission state/counters) + prom_query_budget (the local
    gateway-to-Prometheus admission state/counters) + telemetry_read_stale /
    telemetry_read_recovered / otlp_backend_disabled / otlp_backend_recovered
    (runner-observability staleness and OTLP recovery state) + exec_envelope
    (2026-08-24 runner batch R-4 — exec envelope transfer size/time cost) +
    editable_pth_repaired + editable_direct_url_repaired +
    exec_editable_install_poisoned (editable-install repair audit, including
    the pre-exec poisoned-install guard) +
    checkpoint_table_sizes (Task #1545a's post-vacuum absolute gauges) +
    agent_boot_failed (an earlier Task's visible process-boot failure marker) +
    gate_auth_probe_failed (an earlier Task's gate auth-probe failure
    classification event) + plugin_load_failed (2026-08-28 observability
    station batch).
    Bump deliberately when adding a telemetry event, never to silence a
    drift."""
    from base.telemetry import _TELEMETRY_KINDS

    assert telemetry_events() == frozenset(_TELEMETRY_KINDS)
    # Main's exec_envelope raised this to 107; the resolution change moves two
    # legacy markers to telemetry and adds three new resolution events;
    # checkpoint_table_sizes and an earlier Task's repair audit raise it to 114;
    # agent_boot_failed raises it to 115; gate_auth_probe_failed
    # raises it to 116; the heartbeat circuit breaker adds the
    # five breaker/emergency-compact kinds, raising it to 124; the watchdog
    # respawn breaker adds respawn_breaker_open, raising it to 125;
    # the gateway auth-401 aggregate adds auth401_rejected,
    # raising it to 126; hook_timing (an earlier Task's per-hook node attribution)
    # raises it to 127; the agent-registry max-id gauge adds
    # agent_registry, raising it to 128; archive_fetch_degraded
    # raises it to 129; deleting the hibernation chain's agent_hibernating +
    # agent_swapped_in (an earlier Task phase 2) drops it back to 127;
    # memory_search_stats (an earlier Task's row-growth monitoring) raises it
    # back to 128; page_restore_notified (an earlier Task direction B — the
    # reconcile close path's re-serve notice) raises it to 129; root_health_tick
    # (P1-4's completed-round freshness gauge) raises it to 131; `llm_retry`
    # records retry duration and exec_editable_install_poisoned (the pre-exec
    # poisoned-install guard, an earlier Task) bring it to 133; exec_child_boot
    # and compaction_completed bring the current total to 135;
    # remote PITR inventory and scheduled recovery-proof failures raise it to
    # 137; restart_handoff_host_unhealthy (an earlier Task's hosted restart
    # handoff failure marker) raises it to 138; host_stale_running_settled
    # (the hosted boot settle of rows a dead host left running) raises it to
    # 139; host_dispatcher_scan_failed raises it to 140;
    # host_stdout_log_rotated (an earlier task's raw-transcript size rotation)
    # raises it to 141; host_config_rejected (an earlier Task's wake-time model-config
    # fail-fast) raises it to 142; wake_degraded + wake_restored (an earlier Task's
    # RedisInboundListener wake-health episodes) raise it to 144;
    # host_turn_stall_detected / _timeout / _uncancellable / _aborted (task
    # #2417's turn-level fake-alive detection + stall guard) raise it to 147;
    # and the schedule_self_respawn removal takes restart_cas_lost back out,
    # which the guard below keeps asserted. Gateway SSE lifecycle, process,
    # and event-loop metrics bring the total to 150; delivery_poisoned raises
    # it to 151; loki_write_path_probe_failed raises it to 152; the watchdog
    # resurrection-failure suppressor raises it to 153; schedule_stalled
    # (an earlier Task's two-hour session-silence alert) raises the current total to 154;
    # heartbeat_backoff_raised + heartbeat_backoff_reset (an earlier Task's B7
    # platform-side nudge backoff) raise it to 156; ci_usage_daily (Task
    # #2579's C9 daily reconciliation) raises it to 157; the corpse reaper
    # (an earlier Task's crash-dead hosted rows: host_turn_corpse_marked,
    # corpse_stamp_failed, corpse_reaper_terminated, corpse_reaper_failed,
    # corpse_reaper_publish_failed) raises it to 162; shell_ttl_renewed
    # (an earlier Task's explicit shell-TTL renewal) raises it to 163;
    # exec_request_quarantine (an earlier issue's stale exec-evidence preservation)
    # raises it to 164; chrome_page_ttl_renewed (an earlier task's Chrome page TTL)
    # raises it to 165; compact_boundary_stamp (an earlier task's failed compact
    # boundary anchor stamp) raises it to 166; the root self-check (P7 W1.2b,
    # an earlier task) adds root_chain_broken + root_restart_breaker_open, raising
    # it to 168; the permissions-helper healthcheck adds
    # permissions_helper_unhealthy + permissions_helper_repair_failed, raising
    # it to 170; the PR-flow sampler (an earlier task's pr_flow_daily + pr_flow_run
    # gauges) raises the current total to 172; host_admission_wait_exceeded
    # (an earlier task's fair admission queue — one report per wait episode) raises
    # the current total to 173; host_config_normalized (an earlier task's wake-time
    # normalization of a withdrawn model pin) raises the current total to 174;
    # pause_lifecycle_wait (an earlier task's bounded wait for an in-flight agent
    # lifecycle command) raises the current total to 175;
    # exec_request_bounded_quarantine and hosted_boot_recovery_stalled (task
    # #3619's bounded disposition of unreadable exec evidence and its
    # consecutive-boot recovery escalation) raise the current total to 177;
    # the settled-abort inbound reconcile (an earlier task:
    # host_abort_reconcile_skipped + host_abort_reconcile_failed) raises the
    # current total to 179; the recovery circuit breaker (an earlier task's
    # recovery_breaker_halt — the halt after consecutive permanent provider
    # rejections) raises the current total to 180; the recrash prompt reap
    # (an earlier task: host_recrash_reap_skipped) raises the current total to 181;
    # the stalled crash-marked recovery decision (an earlier task's
    # delivery_recovery_decision) raises the current total to 182; the
    # deferred-delivery outbox (an earlier task's delivery_outbox_flushed +
    # delivery_outbox_abandoned) raises it to 184; the converge-side
    # ava-ops dashboard render-failure guard (an earlier task S3's
    # lgtm_dashboard_render_failed) raises the current total to 185; the
    # deepseek stall-wave mitigation (an earlier task's stream_stall_pair_terminated
    # — two adjacent stalls ended a call early) raises the current total to 186;
    # fleet_graph_stale (an earlier task's stale-serving degradation episode)
    # raises the current total to 187; the billing batch-recovery run (task
    # #3919's billing_resurrect_run — the operator-triggered post-outage rescue)
    # raises the current total to 188; the delta read-compat reconstruction
    # (an earlier task's delta_read_compat — a delta-written checkpoint materialized
    # for a plain reader) raises the current total to 189; the task-registry
    # usage-write warning (an earlier task's task_usage_record_failed) raises the
    # current total to 190; the stats-dashboard stale fallback (an earlier task's
    # stats_dashboard_stale — the route serving its last-good response after a
    # failed recompute) raises the current total to 191; the finished-turn
    # inbound reconcile (an earlier task: host_turn_reconcile_skipped +
    # host_turn_reconcile_failed) raises the current total to 193.
    # impersonation core-component death auto-stop (an earlier task:
    # impersonation_aborted) raises the current total to 194; the update
    # straggler reap (an earlier task: update_straggler_reaped +
    # update_straggler_reap_settled) raises the current total to 196; the
    # corpse reaper's crash-recovery wake family (an earlier task:
    # crash_recovery_wake_queued / _attempted / _deferred) raises it to 199; the
    # reap-truncation close (an earlier task: host_turn_truncated +
    # host_held_wake_truncated — the update straggler reap ending a turn or held
    # wake quietly instead of as an unclassified crash) raises the current total
    # to 201; the closure-reopen marker (an earlier task: agent_reopened — a closed
    # agent's never-auto-resurrect marker cleared by an explicit resurrect)
    # raises the current total to 202; the commanded force-terminate close
    # (an earlier task: host_turn_force_terminated + host_held_wake_force_terminated —
    # an applied force terminate of the turn's own incarnation ending it quietly
    # instead of as an unclassified crash) raises the current total to 204; the
    # converge-preserve signal (an earlier task's converge_file_preserved — a locally
    # modified rendered destination preserved instead of overwritten) raises the
    # current total to 205; the write-side model-settlement family (an earlier task:
    # spawn_config_normalized / spawn_overlay_model_normalized /
    # restart_config_normalized) raises it to 208; the daily debt-sweep dispatch
    # (an earlier task: debt_sweep_daily) raises it to 209; the CI-run observability
    # trio (an earlier task: ci_runs_daily / ci_workflow_window / ci_runs_run) raises
    # it to 212; persistent Loki write-path throttling raises it to 213;
    # schema_mismatch_blocked raises it to 214; the hierarchy
    # trigger + guardrail quintet (an earlier task: hierarchy_enqueue_failed /
    # hierarchy_regen_alert / hierarchy_regen_halt / hierarchy_regen_low_reuse /
    # hierarchy_regen_budget_tripped) raises it to 219; pause_orphan_claim_settled
    # (an earlier task's parked orphan settlement) raises it to 220; the backup/PITR
    # operation custody alert (backup_operation_custody) raises it to 221.
    # The recovery wake pacing pair (an earlier task: host_recovery_wake_started /
    # host_recovery_wake_released) raises it to 222. The lifecycle retires the
    # source-tree repair (its source_tree_reset audit had no emitter left) and
    # adds the auto-resurrect outcome pair (auto_resurrect_refused /
    # auto_resurrect_failed); retiring the closed-agent concept
    # (decisions/2026-09-27-terminate-has-no-closed-state.md: no agent_reopened)
    # lowers the total by one, to 221. The inbound reconcile's settled-history
    # fallback raises it to 222. Retiring the update straggler
    # reap (decisions/2026-09-30-remove-straggler-reap.md: the reaped/settled
    # pair and the two quiet-close events) lowers it by four, to 218. The unit
    # intent store's recorded-failure pair (an earlier task: root_restart_failed —
    # an interrupted replacement's explicit failure state — and
    # root_restart_cleared) raises it to 220. Retiring the PITR stack
    # (decisions/2026-10-02-delete-the-self-written-pitr-stack.md: no remote
    # inventory snapshot) lowers the current total by one, to 219. The root unit
    # alert pair (an earlier task B route: root_unit_alert_fired — a unit entered an
    # alertable failure state — and root_unit_alert_resolved) raises the
    # current total to 221. The custody reconcile audit (an earlier task C route:
    # custody_reconcile — releases always report; a retained record on first
    # sight and on evidence change, with its evidence) raises the current total
    # to 222. The Postgres stop escalation (postgres_stop_escalated — a fast
    # shutdown ended by an immediate one, with the leftover processes killed)
    # raises it to 223. The exec memory guard's kill (exec_memory_guard_killed)
    # raises it to 224. The audit write failure (audit_write_failed — an audit event
    # that could not be recorded in audit_events) raises it to 225.
    assert "restart_cas_lost" not in _TELEMETRY_KINDS
    assert "agent_reopened" not in _TELEMETRY_KINDS
    for retired in (
        "update_straggler_reaped",
        "update_straggler_reap_settled",
        "host_turn_truncated",
        "host_held_wake_truncated",
    ):
        assert retired not in _TELEMETRY_KINDS
    # The suffix diagnostic adds one; retiring tool-call concatenation removes one.
    assert "multiple_tool_calls_merged" not in _TELEMETRY_KINDS
    assert len(_TELEMETRY_KINDS) == 225
    assert payload_keys("debt_sweep_daily") == (
        "day",
        "scan_status",
        "action",
        "worker_agent_id",
    )
