from __future__ import annotations

from pydantic import Field

from base.config.base import EnvSettings
from base.config.domains.daemon.personal_dream_fields import PersonalDreamFields
from base.config.domains.daemon.workspace_hygiene_fields import WorkspaceHygieneFields


class DaemonSettings(
    PersonalDreamFields,
    WorkspaceHygieneFields,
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

    host_harness_switch_stage_timeout_seconds: float = Field(
        title="Harness switch stage timeout (seconds)",
        default=10.0,
        gt=0,
        allow_inf_nan=False,
        alias="MEIVA_HOST_HARNESS_SWITCH_STAGE_TIMEOUT_SECONDS",
        description="Time allowed independently for the previous harness to exit, its record tail to settle, and the target record start to be verified. Upon timeout the host records a history gap and commits the switch with the verified cuts available.",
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
