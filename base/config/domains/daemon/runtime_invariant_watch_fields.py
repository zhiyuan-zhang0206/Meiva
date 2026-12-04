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
            "or I7) must persist before it is confirmed, sent to #405 and #1818, and emitted as "
            "runtime_invariant_violation. Default 2 rounds (~5 minutes between two consecutive "
            "checks) absorbs single-round write/seal/publication races without needing timestamp "
            "columns on event rows, while surfacing real incidents within 5-10 minutes."
        ),
        json_schema_extra={
            "capability": "common",
            "restart_required": "schedule",
            "writable": True,
            "sensitive": False,
            "scope": "cluster-pinned",
        },
    )
