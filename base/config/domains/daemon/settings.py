from __future__ import annotations

from typing import Literal

from pydantic import Field, model_validator

from base.config.base import EnvSettings
from base.config.domains.daemon.delivery_watchdog_fields import DeliveryWatchdogFields


class DaemonSettings(
    DeliveryWatchdogFields,
    EnvSettings,
):
    host_max_concurrent_turns: int = Field(
        title="Maximum concurrent agent turns per host",
        default=0,
        ge=0,
        alias="MEIVA_HOST_MAX_CONCURRENT_TURNS",
        description="Hosted agent-runner: optional limit on active agent continuations. Zero (default) disables this admission limit; positive values queue excess agents until a running agent idles or exits. A continuation includes model/tool waits and may span many steps. Database client pools and provider concurrency have separate budgets; this setting does not resize them. Set a positive limit when host memory or execution capacity requires one.",
        json_schema_extra={
            "help_text": "Set 0 to allow unlimited concurrent turns.",
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_admission_wait_alert_seconds: float = Field(
        title="Agent turn queue alert threshold (seconds)",
        default=2400.0,
        gt=0,
        alias="MEIVA_HOST_ADMISSION_WAIT_ALERT_SECONDS",
        description="Hosted agent-runner: a turn queued on the admission gate (MEIVA_HOST_MAX_CONCURRENT_TURNS) for at least this many seconds emits one host_admission_wait_exceeded anomaly event per wait episode. Default 2400s mirrors the wedged-turn budget (MEIVA_WEDGED_AGENT_INBOUND_AGE_SECONDS) so 'too long' has one dialect, but the two knobs are independent: queue wait is capacity pressure, not a stalled turn, and the wait is exempt from stall cancellation. The event is a signal, never a cancellation; raise the limit or inspect the turns holding slots.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_db_pool_max_size: int = Field(
        title="Agent host workload database connection limit",
        default=64,
        gt=0,
        alias="MEIVA_HOST_DB_POOL_MAX_SIZE",
        description="Hosted agent-runner: maximum workload/checkpoint client connections per host, independent of active agent count. Connections open on demand. Budget the sum of all hosts' workload and control pools plus other clients below PgBouncer max_client_conn (or PostgreSQL max_connections when connecting directly). This is a client connection budget, not a measured database throughput limit.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_control_pool_max_size: int = Field(
        title="Agent host control database connection limit",
        default=8,
        gt=0,
        alias="MEIVA_HOST_CONTROL_POOL_MAX_SIZE",
        description="Hosted agent-runner: maximum client connections reserved for ownership, lifecycle, recovery, and durable scans. Workload borrowers cannot consume this pool. Both pools still share the same PgBouncer backend pool; this reserves client capacity only. Include it in the cluster-wide client connection budget.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_agent_cache_size: int = Field(
        title="Agent runtimes kept warm per host",
        default=32,
        alias="MEIVA_HOST_AGENT_CACHE_SIZE",
        description="Hosted agent-runner: how many agents' prepared runtimes (chat model + this agent's startup housekeeping already done for them) the host keeps warm, evicted least-recently-used. A cold entry costs one model build plus this agent's startup housekeeping on its next wake; an unbounded cache would let a fleet-wide wake burst hold one per local agent forever.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_agent_idle_ttl_seconds: float = Field(
        title="Idle agent runtime retention (seconds)",
        default=900.0,
        alias="MEIVA_HOST_AGENT_IDLE_TTL_SECONDS",
        description="Hosted agent-runner: how long a prepared agent runtime survives with no turn before the host drops it. The size cap alone would keep a long-silent agent warm forever on a lightly loaded runner; this is the other half, so a runner that goes quiet returns to holding nothing.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_turn_no_progress_timeout_seconds: float = Field(
        title="Agent turn stall timeout (seconds)",
        default=2400.0,
        alias="MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS",
        description="Hosted agent-runner: a graph invocation whose per-agent turn clock has shown no activity (a LangGraph node enter, a completed LLM step) for this long is treated as turn-level fake-alive and aborted: the invocation is cancelled with the bounded unwind, the row settles to idling, one Error event is emitted, and the next wake resumes from the checkpoint. The default covers exec_node_timeout (1200s) plus the LLM retry budget plus margin, matching MEIVA_WEDGED_AGENT_INBOUND_AGE_SECONDS. A days-long turn that keeps stepping is never aborted — only no-progress counts.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    host_turn_progress_scan_interval_seconds: float = Field(
        title="Agent turn progress check interval (seconds)",
        default=30.0,
        alias="MEIVA_HOST_TURN_PROGRESS_SCAN_INTERVAL_SECONDS",
        description="Hosted agent-runner: how often the no-progress stall guard polls the per-agent turn clock while a graph.ainvoke is running. Poll cadence only — it changes detection latency, never the abort threshold (MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS).",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    held_settle_budget_s: float = Field(
        title="Takeover checkpoint settlement timeout (seconds)",
        default=5.0,
        gt=0,
        alias="MEIVA_HOST_HELD_SETTLE_BUDGET_S",
        description="Hosted agent-runner: the whole wall-clock budget the wake that ends a takeover may spend settling its one owed checkpoint write before it fails closed (three synchronous attempts inside that wake, geometric backoff). Five seconds — the deploy family's HANDOFF_SETTLE_RETRY_BUDGET_S — because the retry runs inside a wake that already holds the incarnation and single-flight: it must finish while the wake is still the wake. This is the knob that turns 'slow' into an error event, so raise it when a cold pool's first dial or a cross-machine checkpoint read legitimately outlasts five seconds; it costs wall clock on the failing path only. The value must stay below the turn's own no-progress bound (MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS) and below the deploy family's NO_PROGRESS_TIMEOUT_S and CORPSE_REAP_GRACE_S, and above the two backoffs the retry pays before its third attempt: this domain refuses the turn bound, and the host root refuses the rest at boot through the clock lattice's declared orderings.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    harness_registration_ttl_seconds: float = Field(
        title="External harness registration lifetime (seconds)",
        default=3600.0,
        gt=0,
        alias="MEIVA_HARNESS_REGISTRATION_TTL_SECONDS",
        description="Hosted agent-runner: how long a provider harness registration stays usable after its last renewal. The bridge refreshes it throughout a running turn, including periods without provider output. An abandoned registration expires so a reused controller pid cannot inherit its attachment.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    harness_skip_permissions: bool = Field(
        title="Skip external harness approval prompts",
        default=True,
        alias="MEIVA_HARNESS_SKIP_PERMISSIONS",
        description="Hosted agent-runner: pass the external CLI its skip-approvals flag. Default true because a hosted turn has nobody at the terminal to answer an approval prompt, so a prompt is a hang rather than a decision; an operator who wants the CLI's own flow sets it false, per agent through config_overlay.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-default",
            "per_agent": True,
            "lifecycle": "live",
        },
    )

    page_server_poll_interval_seconds: float = Field(
        title="Published page check interval (seconds)",
        default=2.0,
        alias="MEIVA_PAGE_SERVER_POLL_INTERVAL_SECONDS",
        description="Page server supervisor daemon poll interval (seconds): how often it reconciles open agent_pages rows against live page sessions.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    page_server_db_failure_exit_seconds: float = Field(
        title="Page server database failure timeout (seconds)",
        default=300.0,
        alias="MEIVA_PAGE_SERVER_DB_FAILURE_EXIT_SECONDS",
        description=(
            "How long the page server may keep failing its reconcile rounds against an "
            "unreachable or stalled database before the process exits for its supervisor "
            "(seconds). A transient stall must not kill the daemon that owns every page "
            "session on the machine, so the round is logged, reported on /healthz and retried; "
            "a sustained outage is a different fact, and a restart is the honest signal for it. "
            "Why 300: it must outlast every bound below it — a 30 s pool acquire plus a 60 s "
            "statement timeout — so one slow operation can never trip it, while five minutes of "
            "consecutive failures cannot be called a blip."
        ),
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    page_default_ttl_seconds: float = Field(
        title="Published page default lifetime (seconds)",
        default=86400.0,
        alias="MEIVA_PAGE_DEFAULT_TTL_SECONDS",
        description="Default lifetime in seconds for agent-published pages when the SDK does not specify ttl. The gateway applies this policy when it registers the page.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    chrome_page_default_ttl_seconds: float = Field(
        title="Browser page default lifetime (seconds)",
        default=86400.0,
        gt=0,
        alias="MEIVA_CHROME_PAGE_DEFAULT_TTL_SECONDS",
        description="Default lifetime in seconds for a Chrome page created through the shared browser (an explicit new_page call, or the auto-created page on a page-less first navigation). The browser-mcp daemon closes the page when the deadline passes; an agent extends it with the renew_page tool, at most 24h per renewal. Mirrors the persistent-shell TTL ruling: a page is a bounded resource, never extended by activity alone.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    notice_ttl_limit_seconds: float = Field(
        title="Notice maximum lifetime (seconds)",
        default=86400.0,
        alias="MEIVA_NOTICE_TTL_LIMIT_SECONDS",
        description="Maximum lifetime in seconds for agent notices. Notices without an explicit expire_at use now + limit; notices requesting a longer lifetime are clamped to this limit.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    ttl_reaper_poll_interval_seconds: float = Field(
        title="Expired resource cleanup interval (seconds)",
        default=60.0,
        alias="MEIVA_TTL_REAPER_POLL_INTERVAL_SECONDS",
        description="TTL reaper service poll interval in seconds for expired pages, browser sessions, notices, impersonation leases and explicitly time-limited persistent shell sessions.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    schedule_fire_log_retention_days: int = Field(
        title="Schedule claim retention (days)",
        default=30,
        alias="MEIVA_SCHEDULE_FIRE_LOG_RETENTION_DAYS",
        description="Days of schedule_fire_log claims kept by the TTL reaper's retention prune. schedule_fire_log is the at-most-once claim ledger of schedule slots; the prune deletes every row whose slot is older than this window.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    schedule_fire_log_cleanup_interval_seconds: float = Field(
        title="Schedule claim cleanup interval (seconds)",
        default=86400.0,
        alias="MEIVA_SCHEDULE_FIRE_LOG_CLEANUP_INTERVAL_SECONDS",
        description="How often the TTL reaper runs the schedule_fire_log retention prune (the clock is kept in maintenance_state, so a restart does not reset it). One bounded DELETE per pass; the default keeps a single daily pass.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    health_restart_lease_grace_s: float = Field(
        title="Restart delay for active impersonation (seconds)",
        default=30.0,
        ge=0,
        alias="MEIVA_HEALTH_RESTART_LEASE_GRACE_S",
        description="Seconds the root health monitor holds the FIRST restart of one outage when this machine carries a live impersonation lease, so a takeover session is not cut off mid-work; the probe is re-read when the window ends and a unit that answers again cancels the restart. Zero disables the courtesy, and later attempts of the same outage are never held.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "host",
            "remote_writable": False,
        },
    )

    health_probe_agent_min: int = Field(
        title="Minimum active agents for health check",
        default=1,
        alias="MEIVA_HEALTH_PROBE_AGENT_MIN",
        description="Minimum running/idling agents the health-probe requires for a healthy verdict. A dev/QA cluster (any non-default home) has this seeded to 0 in its `.env` at birth: with no resident agents by design, the check would otherwise fail forever and --auto-rollback would cycle the checkout (2026-08-10 preview and 2026-09-12 dev-worktree incidents). An explicit value — including the prod default 1 — stands as written.",
        json_schema_extra={
            "restart_required": "",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    heartbeat_enabled: bool = Field(
        title="Enable idle agent check-ins",
        default=True,
        alias="MEIVA_HEARTBEAT_ENABLED",
        description="Run the heartbeat daemon on the gateway. On by default; set false to disable idle-agent check-ins cluster-wide.",
        json_schema_extra={
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )

    heartbeat_interval_seconds: float = Field(
        title="Idle agent check interval (seconds)",
        default=300.0,
        alias="MEIVA_HEARTBEAT_INTERVAL_SECONDS",
        description="Heartbeat daemon poll interval (seconds): how often it scans idle agents and sends a check-in to those that haven't paused. Longer = less disturbance, slower stall detection.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    heartbeat_idle_threshold_seconds: float = Field(
        title="Idle time before agent check-in (seconds)",
        default=300.0,
        alias="MEIVA_HEARTBEAT_IDLE_THRESHOLD_SECONDS",
        description="Minimum idle time (seconds) since an agent's last completed turn before the heartbeat checks in on it. Measured from last activity, not status change, so an ops restart never resets the timer.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    heartbeat_backoff_consecutive_noop_nudges: int = Field(
        title="Unanswered check-ins before slowing reminders",
        default=3,
        alias="MEIVA_HEARTBEAT_BACKOFF_CONSECUTIVE_NOOP_NUDGES",
        description="Platform-side nudge backoff (B7): consecutive heartbeat nudges that produce no real inbound and no agent pause raise the agent's backoff level, stretching the reminder interval by 2^level (cap 24h). Real inbound or a pause resets it.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    heartbeat_backoff_max_interval_seconds: float = Field(
        title="Maximum check-in interval (seconds)",
        default=86400.0,
        alias="MEIVA_HEARTBEAT_BACKOFF_MAX_INTERVAL_SECONDS",
        description="Ceiling (seconds) on the backoff-stretched heartbeat reminder interval: an agent that keeps receiving check-ins without doing work has its reminder floor stretched to heartbeat_interval_seconds * 2^level, and this is where that floor stops growing. Why a day: a check-in is a backed-off agent's only route back to work, so the ceiling is what decides how long a genuinely wedged agent can stay silent — a day keeps it reachable without giving up on it, while the steady-state nudge rate stays near zero (at the default 5-minute interval the stretch is already 21 hours at level 8).",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    wedged_agent_inbound_age_seconds: float = Field(
        title="Pending message age for stalled agent detection (seconds)",
        default=2400.0,
        alias="MEIVA_WEDGED_AGENT_INBOUND_AGE_SECONDS",
        description="Minimum age (seconds) of an unconsumed pending inbound before a running agent is considered wedged. Default 2400s (40 min) — exec_node_timeout_seconds (1200s) + LLM retry budget plus margin. Raise for agents doing long-running work; lower for tighter detection.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_maintenance_interval_seconds: float = Field(
        title="Event maintenance interval (seconds)",
        default=3600.0,
        alias="MEIVA_EVENTS_MAINTENANCE_INTERVAL_SECONDS",
        description="Events-maintenance daemon poll interval (seconds): how often it recovers observations, replays the mirror and re-aggregates the last closed days. Hourly keeps the durable ledger fresh and recovers a downtime gap within the hour.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_maintenance_pass_deadline_s: float = Field(
        title="Event maintenance timeout (seconds)",
        default=1500.0,
        alias="MEIVA_EVENTS_MAINTENANCE_PASS_DEADLINE_S",
        description="Hard deadline in seconds for one hourly events-maintenance pass. Exceeding this bound wedges the loop for watchdog respawn.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_escalation_mode: Literal["off", "shadow"] = Field(
        title="Alert escalation mode",
        default="shadow",
        alias="MEIVA_EVENTS_ESCALATION_MODE",
        description="What the alert escalation pass does with an open critical/error episode older than the age floor: `shadow` decides and records what a person would have been told, without sending; `off` skips the pass. Delivery is a later slice, so there is no `live` value to select yet.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_escalation_interval_seconds: float = Field(
        title="Alert escalation check interval (seconds)",
        default=60.0,
        alias="MEIVA_EVENTS_ESCALATION_INTERVAL_SECONDS",
        description="Escalation pass interval (seconds). One minute keeps the decision within the responsiveness a P1 needs without polling faster than a person can act.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_escalation_min_age_seconds: float = Field(
        title="Alert age before escalation (seconds)",
        default=600.0,
        alias="MEIVA_EVENTS_ESCALATION_MIN_AGE_SECONDS",
        description="How long an open critical/error episode must persist (seconds) before it counts as unanswered. Ten minutes leaves room for the on-duty agent the alert wakes first; the value is the user's attention budget, not a technical bound.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_escalation_cooldown_seconds: float = Field(
        title="Alert escalation cooldown (seconds)",
        default=1800.0,
        alias="MEIVA_EVENTS_ESCALATION_COOLDOWN_SECONDS",
        description="Minimum gap (seconds) between two escalation decisions for the same episode. Stored on the ledger row, so a restart cannot reset the wait.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_maintenance_resolution_deadline_s: float = Field(
        title="Event resolution timeout (seconds)",
        default=600.0,
        alias="MEIVA_EVENTS_MAINTENANCE_RESOLUTION_DEADLINE_S",
        description="Hard deadline in seconds for one events-maintenance class-resolution pass; exceeding it wedges the loop for watchdog respawn.",
        json_schema_extra={
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_resolution_burst_threshold: int = Field(
        title="Event count to reopen a dismissed class",
        default=5,
        ge=0,
        alias="MEIVA_EVENTS_RESOLUTION_BURST_THRESHOLD",
        description="A dismissed Loki event class reopens when its trailing ten-minute count is greater than this threshold. 0 reopens on the first matching event; the default 5 leaves normal low-volume recurrence dismissed.",
        json_schema_extra={
            "help_text": "Set 0 to reopen a dismissed class on its first matching event.",
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_resolution_interval_seconds: int = Field(
        title="Event resolution check interval (seconds)",
        default=300,
        ge=1,
        alias="MEIVA_EVENTS_RESOLUTION_INTERVAL_SECONDS",
        description="Cadence in seconds for the immutable-event class-resolution slice: Loki count queries, burst reopen safety valve, and the six-hour unresolved gauges.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_auto_dismiss_enabled: bool = Field(
        title="Automatically dismiss stable event classes",
        default=False,
        alias="MEIVA_EVENTS_AUTO_DISMISS_ENABLED",
        description="Enable the daily stable-class auto-dismiss scan. Off by default: the normal resolution flow is an explicit authenticated API call by the ops agent or operator.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    events_auto_dismiss_days: int = Field(
        title="Stable event class age before dismissal (days)",
        default=7,
        ge=1,
        alias="MEIVA_EVENTS_AUTO_DISMISS_DAYS",
        description="Days of consecutive non-empty six-hour Loki slices required before the optional stable-class auto-dismiss creates a dismissal.",
        json_schema_extra={
            "capability": "gateway",
            "restart_required": "all",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    computer_use_lease_s: float = Field(
        title="Computer screen ownership timeout (seconds)",
        default=30.0,
        alias="MEIVA_COMPUTER_LEASE_S",
        description="Computer-use screen-ownership lease: a holder that sends no action for this long loses the screen (Phase 2, an earlier task).",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )

    computer_use_queue_timeout_s: float = Field(
        title="Computer action queue timeout (seconds)",
        default=30.0,
        alias="MEIVA_COMPUTER_QUEUE_TIMEOUT_S",
        description="How long a computer-use action waits in the FIFO queue before failing with 'screen busy' (Phase 2, an earlier task).",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )

    computer_use_session_idle_s: float = Field(
        title="Computer session idle timeout (seconds)",
        default=600.0,
        alias="MEIVA_COMPUTER_SESSION_IDLE_S",
        description="Computer-use task-session idle threshold: a task_id with no action for this long emits computer_session_end (Phase 2, an earlier task).",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )

    computer_use_loop_stall_s: float = Field(
        title="Computer service stall timeout (seconds)",
        default=180.0,
        alias="MEIVA_COMPUTER_LOOP_STALL_S",
        description="Computer-use daemon loop-liveness window (seconds): a run loop that has not ticked for this long dumps all thread stacks and exits for a supervisor restart (2026-10-04: a wedged loop left the unit unstoppable for ~15 minutes).",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )

    computer_use_shutdown_drain_s: float = Field(
        title="Computer service shutdown drain timeout (seconds)",
        default=5.0,
        alias="MEIVA_COMPUTER_SHUTDOWN_DRAIN_S",
        description="Computer-use daemon shutdown drain window (seconds): on stop, the daemon cancels its client handlers and waits at most this long for the listener to finish, then dumps all thread stacks and exits for a supervisor restart (2026-10-04: an unbounded drain left the process half-down — listener closed, stop signal consumed). Keep it below the supervisor's stop window (10s) so the drain reports first.",
        json_schema_extra={
            "capability": "agent-runner",
            "restart_required": "",
            "writable": False,
            "sensitive": False,
            "scope": "host",
            "remote_writable": True,
        },
    )

    @model_validator(mode="after")
    def _the_settle_budget_stays_under_the_turns_stall_bound(self) -> DaemonSettings:
        # meiva:note
        # The two deploy-family orderings are the clock lattice's (declared in `base.deploy.timing`
        # and checked at the host root, which may read that module); this is the bound only the
        # configuration knows. A settle that outlives the turn's own no-progress bound would spend
        # a budget the host never gets back.
        budget = self.held_settle_budget_s
        turn_bound = self.host_turn_no_progress_timeout_seconds
        if budget >= turn_bound:
            raise ValueError(
                f"MEIVA_HOST_HELD_SETTLE_BUDGET_S={budget:g}s must stay below "
                f"MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS={turn_bound:g}s: a settle that "
                "outlives the turn's own no-progress bound spends a budget the host never gets back"
            )
        return self
