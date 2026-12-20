"""Run status values shared by browser and attached SDK clients."""

from typing import Literal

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
