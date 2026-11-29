# meiva:link gateway/agents/docs/agent-transfer.md

from collections.abc import Awaitable, Callable

from fastapi import HTTPException, Request

from base.api_contracts.idempotency import stored_key
from gateway.agents.launch.scheduled_lifecycle import (
    AppointmentIdentity,
    arm_appointment,
    find_appointment,
)
from gateway.agents.transfer.authority import Operation
from ops.rpc_schemas.transfer import TransferAgentRequest


async def schedule_transfer(
    request: Request,
    agent_id: int,
    body: TransferAgentRequest,
    at: str,
    principal: str,
    *,
    precheck: Callable[[], Awaitable[object]],
) -> dict[str, object]:
    if "source" not in await request.json():
        raise HTTPException(422, "--at requires explicit source")
    operation = Operation.of(principal, agent_id, body, at=at)
    key = stored_key(
        "transfer-appointment", principal, "POST", "/api/agents/transfer", operation.key
    )
    identity = AppointmentIdentity(key, operation.digest)
    existing = await find_appointment(request, identity)
    if existing is not None:
        return existing.response()

    command = [
        "meiva",
        "agents",
        "transfer",
        str(agent_id),
        "--to",
        body.to_machine,
        "--source",
        body.source,
        "--scheduled-attempt",
        f"--operation-key={operation.key}",
    ]
    command.extend(["--message", body.message] if body.message is not None else ["--no-message"])
    try:
        await precheck()
        return await arm_appointment(
            request,
            agent_id,
            action="transfer",
            at=at,
            source=body.source,
            message=body.message,
            command=command,
            identity=identity,
        )
    except HTTPException:
        existing = await find_appointment(request, identity)
        if existing is None:
            raise
        return existing.response()
