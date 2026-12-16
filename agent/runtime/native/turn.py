# meiva:link services/docs/agent_runner_side/checkpoint-writes.md

import asyncio
from collections.abc import Callable

from langchain_core.runnables import RunnableConfig
from psycopg import OperationalError
from psycopg_pool import PoolTimeout

from agent.checkpoint import CHECKPOINT_INTERVAL_KEY
from agent.runtime.native.seal import (
    NATIVE_TIMELINE_TURN,
    NATIVE_TIMELINE_TURN_STARTED_AT,
    with_final_checkpoint_writes,
)
from agent.runtime.native_contract import NativeStopAuthority
from base.agents.context import MeivaContext
from base.api_contracts.agent_contract import Harness
from base.log import logger
from base.native_process.runtime_incarnation import (
    NATIVE_CHECKPOINT_CHANNEL,
    StopReceipt,
    StopRequest,
)
from base.native_process.turn_identity import HostedTurnResources, NativeTurn


async def bind_native_turn(
    scope: HostedTurnResources,
    ctx: MeivaContext,
    config: RunnableConfig,
    input_update: dict[str, object],
    *,
    deliver_stop: Callable[[StopRequest], bool] | None,
    stops: NativeStopAuthority | None,
) -> tuple[RunnableConfig, dict[str, object]]:
    incarnation = ctx.original_incarnation
    lease = incarnation.write_lease if incarnation is not None else None
    if ctx.harness is not Harness.MEIVA or incarnation is None or lease is None:
        return config, input_update
    if stops is None:
        raise RuntimeError("the Host must supply the admitted Native stop authority")
    number = 1 if scope.native_turn is None else scope.native_turn.turn + 1
    scope.native_turn = await stops.open_turn(number)
    scope.native_turn.deliver_stop = deliver_stop or scope.native_turn.accept_stop
    # meiva:link services/docs/agent_runner_side/checkpoint-writes.md
    return (
        native_checkpoint_config(
            {
                **config,
                "configurable": {
                    **config.get("configurable", {}),
                    NATIVE_TIMELINE_TURN: number,
                    NATIVE_TIMELINE_TURN_STARTED_AT: scope.native_turn.started_at,
                },
            }
        ),
        {**input_update, NATIVE_CHECKPOINT_CHANNEL: None},
    )


def native_checkpoint_config(config: RunnableConfig) -> RunnableConfig:
    forced = {**config.get("configurable", {}), CHECKPOINT_INTERVAL_KEY: 1}
    return with_final_checkpoint_writes({**config, "configurable": forced})


async def request_stalled_native_stop(
    turn: NativeTurn | None, stops: NativeStopAuthority | None, timeout_s: float
) -> StopRequest | None:
    if turn is None or stops is None:
        return None
    if turn.active_stop is not None:
        return turn.active_stop
    try:
        async with asyncio.timeout(timeout_s):
            request = await stops.claim_stall(turn.turn, timeout_s)
    except (OperationalError, PoolTimeout, TimeoutError):
        logger.opt(exception=True).warning("Native stall stop claim could not reach PostgreSQL")
        return turn.active_stop
    if turn.deliver_stop(request):
        return request
    await stops.seal_unwound(StopReceipt(request=request, state="target_gone"), None)
    return turn.active_stop


async def finish_unwound_native_stop(
    turn: NativeTurn | None,
    stops: NativeStopAuthority | None,
    request: StopRequest | None,
    *,
    effective: bool,
) -> None:
    if turn is None or stops is None or request is None:
        return
    effective |= any(receipt.request == request for receipt in turn.stop_receipts(final=False))
    turn.settle_stop(request, effective=effective)
    await stops.seal_unwound(
        StopReceipt(request=request, state="stopped" if effective else "target_gone"),
        turn.first_stop,
    )
