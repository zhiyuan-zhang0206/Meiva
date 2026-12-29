"""Run status values shared by browser and attached SDK clients."""

from typing import Literal

from base.api_contracts.runtime.agent.agent_liveness import AgentLivenessState, derive_state

AttachedRunStatus = Literal["running", "idle", "unavailable"]
AgentRunStatus = Literal["running", "idling", "unavailable"]


def agent_run_status_from_attached(status: AttachedRunStatus) -> AgentRunStatus:
    mapped: dict[AttachedRunStatus, AgentRunStatus] = {
        "running": "running",
        "idle": "idling",
        "unavailable": "unavailable",
    }
    try:
        return mapped[status]
    except KeyError:
        raise ValueError(f"Unknown attached run status: {status!r}") from None


def agent_liveness_from_attached(
    status: AttachedRunStatus,
    *,
    working: bool | None = None,
    has_live_background: bool = False,
) -> AgentLivenessState:
    """Derive canonical agent liveness from an attached run status and optional axes.

    When ``working`` is omitted (legacy Bridges), ``"running"`` conservatively maps
    to ``working=True`` until the producer reports foreground execution explicitly.
    """
    if status == "unavailable":
        return "unavailable"
    is_working = (status == "running") if working is None else working
    is_active = is_working or has_live_background or status == "running"
    return derive_state(reachable=True, working=is_working, active=is_active)
