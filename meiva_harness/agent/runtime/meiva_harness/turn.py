import asyncio
from collections.abc import Callable

from langchain_core.runnables import RunnableConfig

from base.api_contracts.agent_contract import Harness
from base.log import logger
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_CHANNEL,
    StopReceipt,
    StopRequest,
)
from meiva.support.context import MeivaContext
from meiva.support.turn_resources import HostedTurnResources, MeivaHarnessTurn
from meiva_harness.agent.checkpoint import CHECKPOINT_INTERVAL_KEY
from meiva_harness.agent.runtime.meiva_harness.seal import (
    MEIVA_HARNESS_SETTLEMENT_MARKER,
    MEIVA_HARNESS_TIMELINE_TURN,
    MEIVA_HARNESS_TIMELINE_TURN_STARTED_AT,
    with_final_checkpoint_writes,
)
from meiva_harness.agent.runtime.meiva_harness_contract import MeivaHarnessStopAuthority


async def bind_meiva_harness_turn(
    scope: HostedTurnResources,
    ctx: MeivaContext,
    config: RunnableConfig,
    input_update: dict[str, object],
    *,
    deliver_stop: Callable[[StopRequest], bool] | None,
    stops: MeivaHarnessStopAuthority | None,
) -> tuple[RunnableConfig, dict[str, object]]:
    incarnation = ctx.original_incarnation
    if ctx.harness is not Harness.MEIVA or incarnation is None:
        return config, input_update
    if stops is None:
        raise RuntimeError("the Host must supply the admitted Meiva Harness stop authority")
    number = 1 if scope.meiva_harness_turn is None else scope.meiva_harness_turn.turn + 1
    scope.meiva_harness_turn = await stops.open_turn(number)
    scope.meiva_harness_turn.deliver_stop = deliver_stop or scope.meiva_harness_turn.accept_stop
    return (
        meiva_harness_checkpoint_config(
            {
                **config,
                "configurable": {
                    **config.get("configurable", {}),
                    MEIVA_HARNESS_TIMELINE_TURN: number,
                    MEIVA_HARNESS_TIMELINE_TURN_STARTED_AT: scope.meiva_harness_turn.started_at,
                },
            }
        ),
        {**input_update, MEIVA_HARNESS_CHECKPOINT_CHANNEL: None},
    )


def meiva_harness_checkpoint_config(
    config: RunnableConfig, *, stall_settlement: bool = False
) -> RunnableConfig:
    forced: dict[str, object] = {
        **config.get("configurable", {}),
        CHECKPOINT_INTERVAL_KEY: 1,
    }
    if stall_settlement:
        forced[MEIVA_HARNESS_SETTLEMENT_MARKER] = True
    return with_final_checkpoint_writes({**config, "configurable": forced})


async def request_stalled_meiva_harness_stop(
    turn: MeivaHarnessTurn | None, stops: MeivaHarnessStopAuthority | None, timeout_s: float
) -> StopRequest | None:
    if turn is None or stops is None:
        return None
    if turn.active_stop is not None:
        return turn.active_stop
    try:
        async with asyncio.timeout(timeout_s):
            request = await stops.claim_stall(turn.turn, timeout_s)
    except TimeoutError:
        logger.opt(exception=True).warning("Meiva Harness stall stop claim timed out")
        return turn.active_stop
    if turn.deliver_stop(request):
        return request
    await stops.seal_unwound(StopReceipt(request=request, state="target_gone"))
    return turn.active_stop


async def finish_unwound_meiva_harness_stop(
    turn: MeivaHarnessTurn | None,
    stops: MeivaHarnessStopAuthority | None,
    request: StopRequest | None,
    *,
    effective: bool,
) -> None:
    if turn is None or stops is None or request is None:
        return
    effective |= any(receipt.request == request for receipt in turn.stop_receipts(final=False))
    turn.settle_stop(request, effective=effective)
    await stops.seal_unwound(
        StopReceipt(request=request, state="stopped" if effective else "target_gone")
    )
