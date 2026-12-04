from __future__ import annotations

from pydantic import Field


class RuntimeInvariantWatchFields:
    runtime_invariant_watch_idle_grace_seconds: int = Field(
        title="Grace after idle before flagging an unclosed turn (seconds)",
        default=30,
        ge=0,
        alias="MEIVA_RUNTIME_INVARIANT_WATCH_IDLE_GRACE_SECONDS",
        description=(
            "How many seconds after agents_meta.status_changed_at an inactive agent "
            "(status <> 'running') may still hold an unclosed turn_opened before the runtime "
            "invariant watch records an I4 sighting. Default 30 seconds avoids transient "
            "settlement races when a five-minute check samples right as a turn finishes, while "
            "still surfacing stuck unclosed turns on the next check."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    runtime_invariant_watch_confirm_rounds: int = Field(
        title="Consecutive rounds before confirming a runtime invariant violation",
        default=2,
        ge=1,
        alias="MEIVA_RUNTIME_INVARIANT_WATCH_CONFIRM_ROUNDS",
        description=(
            "How many consecutive rounds of runtime-invariant-watch a violation (I4, I6a, I6b, "
            "or I7) must persist before it is confirmed, sent to the lead and ops agents, and "
            "emitted as runtime_invariant_violation. Default 2 rounds (~5 minutes between two "
            "consecutive checks) absorbs single-round write/seal/publication races without "
            "needing timestamp columns on event rows, while surfacing real incidents within "
            "5-10 minutes."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    runtime_invariant_watch_max_alerts_per_message: int = Field(
        title="Maximum violations listed per aggregated alert message",
        default=20,
        ge=1,
        alias="MEIVA_RUNTIME_INVARIANT_WATCH_MAX_ALERTS_PER_MESSAGE",
        description=(
            "Maximum number of violations rendered in detail inside one round's aggregated "
            "message to each recipient (or one baseline summary); excess items are summarized "
            "as 'and N more'. Default 20 keeps a single inbox message readable during a "
            "cluster-wide outage while preventing per-violation message floods."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    runtime_invariant_watch_acked_check_window: int = Field(
        title="Recent acked publication effects verified per active stream",
        default=20,
        ge=0,
        alias="MEIVA_RUNTIME_INVARIANT_WATCH_ACKED_CHECK_WINDOW",
        description=(
            "How many newest acked publication effects per active stream are cross-checked "
            "against agent_publications each round (via the (agent_id, kind, effect_no) "
            "index). Bounding the window to 20 keeps I6a cost O(active_streams) instead of "
            "scanning historical rows as agent_runtime_effects grows; set 0 to check only "
            "non-acked effects via the partial index."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    runtime_invariant_watch_lead_agent_id: int = Field(
        title="Lead agent receiving runtime invariant alerts and baseline summaries",
        default=405,
        ge=1,
        alias="MEIVA_RUNTIME_INVARIANT_LEAD_AGENT",
        description=(
            "Agent ID of the Meiva P0 lead who receives the first-run/rebuild baseline summary "
            "and confirmed Runtime Protocol invariant alerts. Default 405 is the cluster's "
            "standing Meiva P0 lead."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )

    runtime_invariant_watch_ops_agent_id: int = Field(
        title="Cluster operator agent receiving runtime invariant alerts",
        default=1818,
        ge=1,
        alias="MEIVA_RUNTIME_INVARIANT_OPS_AGENT",
        description=(
            "Agent ID of the Cluster Operator who receives confirmed Runtime Protocol invariant "
            "alerts alongside the lead agent. Default 1818 is the cluster's standing operator."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )
