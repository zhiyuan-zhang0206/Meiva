# meiva:note
# The lifecycle requests the SDK sends for one agent, as values: the same contract as
# `meiva/gateway_client/plans.py`. The actor a call acts as and the idempotency keys are minted by
# the facade and arrive here as strings.
# meiva:link meiva/agents/docs/agents.md
from __future__ import annotations

from meiva.gateway_client.plans import Request


def interrupt_request(agent_id: int, source: str, *, message: str) -> Request:
    return Request(
        "POST",
        f"/api/agents/{agent_id}/interrupt",
        body={"source": source, "message": message},
    )
