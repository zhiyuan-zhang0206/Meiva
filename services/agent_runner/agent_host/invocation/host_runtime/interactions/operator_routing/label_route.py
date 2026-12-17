# meiva:note
# `meiva agents label` on the host that runs the Agent. `CurrentPlacement` brings the call here
# (an External MCP Agent is answered by the bridge first), so the Agent's own host is the only
# writer: the label lands in the Agent's agent.db, inside the scope-checked turn transaction, and
# the reply carries the label the Agent now shows (the empty text clears it, so null).

import asyncio
from collections.abc import Callable
from uuid import UUID

from loguru import logger

from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostScopeCheck

from ...peer.agent_label import effective_label, write_label
from ..operator_contracts import OperatorLabel, operator_json

type JSONAnswer = tuple[int, bytes, str]


async def write_operator_label(
    writes: HostLocalWrites,
    require_agent: Callable[[UUID], UUID],
    birth_label: Callable[[UUID], str | None],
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
            return effective_label(conn, birth_label(agent))

    label = await asyncio.to_thread(write)
    logger.info(
        "[{label}] {body}",
        label="operator",
        event="label_change",
        body=f"Agent {agent} label set by the operator",
        agent_id=str(agent),
        source="operator",
    )
    return operator_json(200, {"agent": str(agent), "label": label})
