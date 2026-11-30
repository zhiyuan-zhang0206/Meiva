# meiva:note
# The lifecycle requests the SDK sends for one agent, as values: the same contract as
# `meiva/gateway_client/plans.py`. The actor a call acts as and the idempotency keys are minted by
# the facade and arrive here as strings.
# meiva:link meiva/agents/docs/agents.md
from __future__ import annotations

from collections.abc import Mapping

from meiva.gateway_client.plans import Request

__all__ = [
    "interrupt_request",
    "restart_request",
]


def restart_request(
    agent_id: int,
    source: str,
    *,
    message: str,
    config_overlay: Mapping[str, object] | None = None,
    at_turn_end: bool = False,
) -> Request:
    body: dict[str, object] = {"source": source, "message": message}
    if config_overlay:
        body["config_overlay"] = dict(config_overlay)
    if at_turn_end:
        body["at_turn_end"] = True
    return Request("POST", f"/api/agents/{agent_id}/restart", body=body)


def interrupt_request(agent_id: int, source: str, *, message: str) -> Request:
    return Request(
        "POST",
        f"/api/agents/{agent_id}/interrupt",
        body={"source": source, "message": message},
    )
