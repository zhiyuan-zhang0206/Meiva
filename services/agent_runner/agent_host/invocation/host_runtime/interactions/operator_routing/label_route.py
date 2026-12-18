# meiva:note
# `meiva agents label` on the host that runs the Agent. `CurrentPlacement` brings the call here
# (an External MCP Agent is answered by the bridge first), so the Agent's own host is the only
# writer: the label lands in the Agent's agent.db, inside the scope-checked turn transaction, and
# the reply carries the label the Agent now shows (the empty text clears it, so null). The host
# then republishes the Agent's cluster summary, so `list_agents` on every host shows the new label.

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from uuid import UUID

from loguru import logger

from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ...peer.agent_label import effective_label, write_label
from ..operator_contracts import OperatorLabel, operator_json

type JSONAnswer = tuple[int, bytes, str]


def _no_label(_agent: UUID) -> str | None:
    return None


def _unpublished(_agent: UUID) -> None:
    return None


@dataclass(frozen=True, slots=True)
class OperatorLabels:
    """What a label write needs besides the Agent's database: its birth label, and the step that
    republishes the Agent's cluster summary after the write."""

    birth: Callable[[UUID], str | None] = _no_label
    published: Callable[[UUID], None] = _unpublished


async def write_operator_label(
    writes: HostLocalWrites,
    require_agent: Callable[[UUID], UUID],
    labels: OperatorLabels,
    agent: UUID,
    authorize: HostScopeCheck,
    body: bytes,
) -> JSONAnswer:
    request = OperatorLabel.model_validate_json(body)
    if request.agent != agent:
        raise ValueError("operator label targets a different Agent")
    _ = require_agent(agent)

    def write() -> str | None:
        with writes.local_turn_transaction(agent, write=True, authorize=authorize) as (conn, _):
            _ = write_label(conn, request.label)
            return effective_label(conn, labels.birth(agent))

    label = await asyncio.to_thread(write)
    await asyncio.to_thread(labels.published, agent)
    logger.info(
        "[{label}] {body}",
        label="operator",
        event="label_change",
        body=f"Agent {agent} label set by the operator",
        agent_id=str(agent),
        source="operator",
    )
    return operator_json(200, {"agent": str(agent), "label": label})
