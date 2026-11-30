# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

import asyncio
from functools import partial

from langchain_core.runnables import RunnableConfig
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from agent.db.native_stop import (
    claim_stall_request,
    claim_stop_request,
    fence_retired_stops,
    seal_unwound_stop,
)
from agent.startup import CHECKPOINT_INTERVAL_KEY
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.log import logger
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    StopReceipt,
    StopRequest,
)
from base.native_process.turn_identity import HostedTurnResources, NativeTurn
from services.agent_runner.agent_host.invocation.native_checkpoint import (
    with_final_checkpoint_writes,
)


async def bind_native_turn(
    scope: HostedTurnResources,
    ctx: MeivaContext,
    agent_id: int,
    config: RunnableConfig,
    input_update: dict[str, object],
) -> tuple[RunnableConfig, dict[str, object]]:
    incarnation = ctx.original_incarnation
    lease = incarnation.write_lease if incarnation is not None else None
    if ctx.harness is not Harness.MEIVA or incarnation is None or lease is None:
        return config, input_update
    if ctx.ops_pool is None:
        raise RuntimeError("hosted Native turn requires its operations pool")
    incarnation.require_agent(agent_id)
    number = 1 if scope.native_turn is None else scope.native_turn.turn + 1
    await fence_retired_stops(ctx.ops_pool, incarnation, number)
    scope.native_turn = NativeTurn(
        agent_id, lease.id, number, partial(claim_stop_request, ctx.ops_pool, incarnation, number)
    )
    # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
    return (
        native_checkpoint_config(config),
        {**input_update, NATIVE_CHECKPOINT_CHANNEL: None},
    )


def native_checkpoint_config(config: RunnableConfig) -> RunnableConfig:
    forced = {**config.get("configurable", {}), CHECKPOINT_INTERVAL_KEY: 1}
    return with_final_checkpoint_writes({**config, "configurable": forced})


async def request_stalled_native_stop(
    ctx: MeivaContext, agent_id: int, timeout_s: float
) -> StopRequest | None:
    turn = ctx.native_turn
    if turn is None or ctx.ops_pool is None:
        return None
    if turn.active_stop is not None:
        return turn.active_stop
    incarnation = ctx.require_original_incarnation(agent_id)
    try:
        async with asyncio.timeout(timeout_s):
            request = await claim_stall_request(ctx.ops_pool, incarnation, turn.turn, timeout_s)
    except (OperationalError, PoolTimeout, TimeoutError):
        logger.opt(exception=True).warning("Native stall stop claim could not reach PostgreSQL")
        return turn.active_stop
    if turn.accept_stop(request):
        return request
    await seal_unwound_stop(
        ctx.ops_pool, incarnation, StopReceipt(request=request, state="target_gone"), None
    )
    return turn.active_stop


async def finish_unwound_native_stop(
    ctx: MeivaContext, agent_id: int, request: StopRequest | None, *, effective: bool
) -> None:
    turn = ctx.native_turn
    if turn is None or ctx.ops_pool is None or request is None:
        return
    effective |= any(receipt.request == request for receipt in turn.stop_receipts(final=False))
    turn.settle_stop(request, effective=effective)
    await seal_unwound_stop(
        ctx.ops_pool,
        ctx.require_original_incarnation(agent_id),
        StopReceipt(request=request, state="stopped" if effective else "target_gone"),
        turn.first_stop,
    )
